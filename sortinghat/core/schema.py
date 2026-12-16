# -*- coding: utf-8 -*-
#
# Copyright (C) 2014-2024 Bitergia
#
# This program is free software; you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation; either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE. See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program. If not, see <http://www.gnu.org/licenses/>.
#
# Authors:
#     Santiago Dueñas <sduenas@bitergia.com>
#     Miguel Ángel Fernández <mafesan@bitergia.com>
#

import datetime
import json
import re

import graphene
import graphql_jwt

from django.conf import settings
from django.core.paginator import Paginator
from django.db import IntegrityError
from django.db.models import (Q, Subquery, JSONField, Count)

from graphene.types.generic import GenericScalar
from graphene.utils.str_converters import to_snake_case

from graphene_django.converter import convert_django_field
from graphene_django.types import DjangoObjectType
from rq.job import JobStatus

from grimoirelab_toolkit.datetime import (str_to_datetime,
                                          InvalidDateError)

from .tenant import get_db_tenant
from .api import (add_identity,
                  delete_identity,
                  update_profile,
                  move_identity,
                  lock,
                  unlock,
                  merge,
                  unmerge_identities,
                  add_organization,
                  add_team,
                  add_domain,
                  add_alias,
                  delete_organization,
                  delete_team,
                  delete_domain,
                  delete_alias,
                  delete_merge_recommendations,
                  enroll,
                  withdraw,
                  update_enrollment,
                  merge_organizations,
                  delete_scheduled_task,
                  update_scheduled_task,
                  review)
from .context import SortingHatContext
from .decorators import (check_auth, check_permissions)
from .errors import InvalidFilterError, EqualIndividualError, InvalidValueError
from .importer.backend import find_import_identities_backends
from .jobs import (affiliate,
                   unify,
                   find_job,
                   get_jobs,
                   get_tenant_queue,
                   recommend_affiliations,
                   recommend_matches,
                   recommend_gender,
                   genderize,
                   import_identities,
                   create_scheduled_task,
                   schedule_task)
from .models import (Organization,
                     Team,
                     Group,
                     Domain,
                     Country,
                     Individual,
                     Identity,
                     Profile,
                     Enrollment,
                     Transaction,
                     Operation,
                     RecommenderExclusionTerm,
                     AffiliationRecommendation,
                     MergeRecommendation,
                     GenderRecommendation,
                     ScheduledTask,
                     Alias,
                     MIN_PERIOD_DATE)
from .recommendations.exclusion import delete_recommend_exclusion_term, add_recommender_exclusion_term


DEFAULT_IMPORT_IDENTITIES_INTERVAL = 60 * 24 * 7  # minutes
DEFAULT_JOB_RESULT_TTL = 60 * 60 * 24 * 7  # seconds


@convert_django_field.register(JSONField)
def convert_json_field_to_generic_scalar(field, registry=None):
    """Convert the content of a `JSONField` loading it as an object"""

    return OperationArgsType(description=field.help_text, required=not field.null)


def parse_date_filter(filter_value):
    """Extract the filter terms from a date filter

    The accepted formats are controlled by regular expressions
    matching two patterns: a comparison operator (>, >=, <, <=) and a date
    OR a range operator (..) between two dates.

    The accepted date format is ISO 8601, YYYY-MM-DDTHH:MM:SSZ, also
    accepting microseconds and time zone offset (YYYY-MM-DDTHH:MM:SS.ms+HH:HH).

    :param filter_value: String containing the filter value

    :returns: A dictionary including an operator and the datetime values
    """
    # Accepted date format is ISO 8601, YYYY-MM-DDTHH:MM:SSZ (no `Z` is accepted too)
    filter_data = {
        "operator": None,
        "date1": None,
        "date2": None
    }

    iso_date_group = r"(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d+)?(Z|\+\d{2}:\d{2})?)"
    # Filter with a comparison operator (>, >=, <, <=) and a date (e.g. `>=YYYY-MM-DDTHH:MM:SS`)
    oper_comparison = r"^(<=?|>=?)%s$" % iso_date_group
    # Filter with a range operator (..) between two dates
    # (e.g. YYYY-MM-DDTHH:MM:SSZ..YYYY-MM-DDTHH:MM:SSZ)
    range_comparison = r"^%s\.{2}%s$" % (iso_date_group, iso_date_group)

    oper_result = re.match(oper_comparison, filter_value)
    range_result = re.match(range_comparison, filter_value)

    if not oper_result and not range_result:
        raise ValueError('Filter format is not valid')

    if oper_result:
        filter_data['operator'] = oper_result.group(1)
        filter_data['date1'] = str_to_datetime(oper_result.group(2))

    if range_result:
        filter_data['operator'] = '..'
        filter_data['date1'] = str_to_datetime(range_result.group(1))
        filter_data['date2'] = str_to_datetime(range_result.group(4))

        if filter_data['date1'] > filter_data['date2']:
            range_msg = 'Date range is invalid. Upper bound must be greater than the lower bound'
            raise ValueError(range_msg)

    return filter_data


class PaginationType(graphene.ObjectType):
    page = graphene.Int(description='Current page.')
    page_size = graphene.Int(description='Number of items per page.')
    num_pages = graphene.Int(description='Total number of pages.')
    has_next = graphene.Boolean(description='Whether there is a page after the current one.')
    has_prev = graphene.Boolean(description='Whether there is a page before the current one.')
    start_index = graphene.Int(description='Index of the first item on the page.')
    end_index = graphene.Int(description='Index of the last item on the page.')
    total_results = graphene.Int(description='Total number of items.')


class OperationArgsType(GenericScalar):
    @classmethod
    def serialize(cls, value):
        value = super().serialize(value)
        if not isinstance(value, dict):
            value = json.loads(value)
        return value


class OperationType(DjangoObjectType):
    class Meta:
        model = Operation


class TransactionType(DjangoObjectType):
    class Meta:
        model = Transaction


class GroupType(DjangoObjectType):
    class Meta:
        model = Group
        exclude = ('path',)
        convert_choices_to_enum = False


class OrganizationType(DjangoObjectType):
    class Meta:
        model = Group
        exclude = ('path', 'depth', 'numchild', 'type', 'parent_org')

    total_enrollments = graphene.Int()

    def resolve_total_enrollments(self, info):
        """Count the number of individuals enrolled in the organization."""

        return self.enrollments.values('individual').distinct().count()


class TeamType(DjangoObjectType):
    class Meta:
        model = Group
        exclude = ('path', 'depth', 'type', 'domains', 'teams', 'aliases')

    subteams = graphene.List(lambda: TeamType)
    parent_org = graphene.Field(OrganizationType)

    def resolve_subteams(self, info):
        return self.get_children().order_by('name').all()


class DomainType(DjangoObjectType):
    class Meta:
        model = Domain


class AliasType(DjangoObjectType):
    class Meta:
        model = Alias


class CountryType(DjangoObjectType):
    class Meta:
        model = Country


class ChangeLogType(DjangoObjectType):
    class Meta:
        model = Transaction


class IndividualType(DjangoObjectType):
    class Meta:
        model = Individual
        exclude = ('match_recommendation_individual_1', 'match_recommendation_individual_2')

    match_recommendation_set = graphene.List(lambda: IndividualRecommendedMergeType)
    changelog = graphene.List(lambda: ChangeLogType)

    @check_auth
    def resolve_match_recommendation_set(self, info):
        indv_recs = []
        recs = (self.match_recommendation_individual_1.filter(applied=None) |
                self.match_recommendation_individual_2.filter(applied=None))
        for rec in recs:
            indv = rec.individual1 if rec.individual1.mk != self.mk else rec.individual2
            indv_recs.append(IndividualRecommendedMergeType(id=rec.id, individual=indv))
        return indv_recs

    @check_auth
    def resolve_changelog(self, info):
        query = Transaction.objects.order_by('-created_at').filter(operations__target=self.mk).distinct()[:10]

        return query


class IdentityType(DjangoObjectType):
    class Meta:
        model = Identity


class ProfileType(DjangoObjectType):
    class Meta:
        model = Profile


class EnrollmentType(DjangoObjectType):
    class Meta:
        model = Enrollment

    group = graphene.Field(GroupType)


class RecommendedAffiliationType(DjangoObjectType):
    class Meta:
        model = AffiliationRecommendation


class RecommendedMergeType(DjangoObjectType):
    class Meta:
        model = MergeRecommendation


class IndividualRecommendedMergeType(graphene.ObjectType):
    id = graphene.Int(description='ID of the recommendation.')
    individual = graphene.Field(IndividualType, description='Individual that matches.')


class RecommendedGenderType(DjangoObjectType):
    class Meta:
        model = GenderRecommendation


class AffiliationRecommendationType(graphene.ObjectType):
    uuid = graphene.String(description='The unique identifier of an individual.')
    organizations = graphene.List(graphene.String, description='List of recommended organizations.')


class MatchesRecommendationType(graphene.ObjectType):
    uuid = graphene.String(description='The unique identifier of an individual.')
    matches = graphene.List(graphene.String, description='List of recommended matches.')


class GenderRecommendationType(graphene.ObjectType):
    uuid = graphene.String(description='The unique identifier of an individual.')
    gender = graphene.String(description='The suggested gender of an individual')
    accuracy = graphene.Int(description='The probability of the gender to be accurate')


class RecommenderExclusionTermType(DjangoObjectType):
    class Meta:
        model = RecommenderExclusionTerm


class ScheduledTaskType(DjangoObjectType):
    class Meta:
        model = ScheduledTask


class AffiliationResultType(graphene.ObjectType):
    uuid = graphene.String(description='The unique identifier of an individual.')
    organizations = graphene.List(
        graphene.String,
        description='List of organizations an individual was affiliated to using matching recommendations.'
    )


class UnifyResultType(graphene.ObjectType):
    merged = graphene.List(
        graphene.String,
        description='List of individuals that were merged using matching recommendations.'
    )


class GenderizeResultType(graphene.ObjectType):
    uuid = graphene.String(description='The unique identifier of an individual.')
    gender = graphene.String(description='The suggested gender of an individual')
    accuracy = graphene.Int(description='The probability of the gender to be accurate')


class JobResultType(graphene.Union):
    class Meta:
        types = (AffiliationResultType,
                 AffiliationRecommendationType,
                 MatchesRecommendationType,
                 UnifyResultType,
                 GenderRecommendationType,
                 GenderizeResultType)


class JobType(graphene.ObjectType):
    job_id = graphene.String(description='Job identifier.')
    job_type = graphene.String(description='Type of job.')
    status = graphene.String(description='Job status (`started`, `deferred`, `finished`, `failed` or `scheduled`).')
    result = graphene.List(JobResultType, description='List of job results.')
    errors = graphene.List(graphene.String, description='List of errors.')
    enqueued_at = graphene.DateTime(description='Time the job was enqueued at.')


class IdentitiesImporterType(graphene.ObjectType):
    name = graphene.String(description='Identities importer name.')
    args = graphene.List(graphene.String, description='List of available arguments.')


class ProfileInputType(graphene.InputObjectType):
    name = graphene.String(required=False, description='Name of the individual.')
    email = graphene.String(required=False, description='Email address of the individual.')
    gender = graphene.String(required=False, description='Gender of the individual.')
    gender_acc = graphene.Int(
        required=False,
        description='Gender accuracy (range of 1 to 100; by default, set to 100).'
    )
    is_bot = graphene.Boolean(required=False, description='Whether an individual is a bot or not.')
    country_code = graphene.String(
        required=False,
        description='ISO-3166 country code. Examples: `DK` for Denmark, `IT` for Italy.'
    )


class ScheduledTaskInputType(graphene.InputObjectType):
    interval = graphene.Int(required=False, description="Period of executions, in minutes. '0' to disable.")
    params = graphene.JSONString(required=False, description="Specific parameters for the job to be scheduled.")


class CountryFilterType(graphene.InputObjectType):
    code = graphene.String(
        required=False,
        description='Filter countries with an ISO Alpha 2 country code. Examples: `DK` for Denmark, `IT` for Italy.'
    )
    term = graphene.String(
        required=False,
        description='Filter countries whose name contains the term.'
    )


class OrganizationFilterType(graphene.InputObjectType):
    name = graphene.String(
        required=False,
        description='Filter organizations with an exact name match.'
    )
    term = graphene.String(
        required=False,
        description='Filter organizations whose name or domains include the term.'
    )


class TeamFilterType(graphene.InputObjectType):
    name = graphene.String(
        required=False,
        description='Filter teams with an exact name match.'
    )
    organization = graphene.String(
        required=False,
        description='Filter teams belonging to this organization.'
    )
    parent = graphene.String(
        required=False,
        description='Filter teams which are subteams of parent.'
    )
    term = graphene.String(
        required=False,
        description='Filter teams whose name include the term.'
    )


class GroupFilterType(graphene.InputObjectType):
    name = graphene.String(
        required=False,
        description='Filter groups with an exact name match.'
    )
    parent = graphene.String(
        required=False,
        description='Filter groups which are subgroups of parent.'
    )
    term = graphene.String(
        required=False,
        description='Filter groups whose name include the term.'
    )


class IdentityFilterType(graphene.InputObjectType):
    uuid = graphene.String(
        required=False,
        description='Find an identity by its unique identifier.'
    )
    term = graphene.String(
        required=False,
        description='Filter individuals whose name, email or username contain the term. '
                    'It cannot be combined with the username, email or name filters.'
    )
    is_locked = graphene.Boolean(
        required=False,
        description='Filters individuals by whether their profiles are locked and cannot be edited.'
    )
    is_bot = graphene.Boolean(
        required=False,
        description='Filters individuals by whether they have been marked as bots.'
    )
    gender = graphene.String(
        required=False,
        description='Filters individuals by their gender.'
    )
    country = graphene.String(
        required=False,
        description='Filters individuals using an ISO Alpha 3 or Alpha 2 country code, or with a country name.\
                     Examples:\n * `GB`\n * `GBR`\n * `United Kingdom`'
    )
    source = graphene.String(
        required=False,
        description='Filters individuals by the data source of their identities.'
    )
    username = graphene.String(
        required=False,
        description='Filters individuals by the exact username of their identities.'
    )
    email = graphene.String(
        required=False,
        description='Filters individuals by the exact email address of their identities.'
    )
    name = graphene.String(
        required=False,
        description='Filters individuals by the exact name of their identities.'
    )
    empty_name = graphene.Boolean(
        required=False,
        description='Filters individuals by whether any of their identities has no name. '
                    'Combined with `source`, only the identities from that source are checked.'
    )
    empty_email = graphene.Boolean(
        required=False,
        description='Filters individuals by whether any of their identities has no email. '
                    'Combined with `source`, only the identities from that source are checked.'
    )
    empty_username = graphene.Boolean(
        required=False,
        description='Filters individuals by whether any of their identities has no username. '
                    'Combined with `source`, only the identities from that source are checked.'
    )
    enrollment = graphene.String(
        required=False,
        description='Filters individuals affiliated to an organization.'
    )
    enrollment_parent_org = graphene.String(
        required=False,
        description='The parent organization the team in the `enrollment`\
        filter belongs to.'
    )
    enrollment_date = graphene.String(
        required=False,
        description='Filter with a comparison operator (>, >=, <, <=) and a date OR with a range operator (..) between\
                     two dates, following ISO-8601 format. Examples:\n* `>=2020-10-12T09:35:06.13045+01:00` \
                     \n * `2020-10-12T00:00:00..2020-11-22T00:00:00`.'
    )
    is_enrolled = graphene.Boolean(
        required=False,
        description='Filter individuals by whether they are affiliated to any organization.'
    )
    last_updated = graphene.String(
        required=False,
        description='Filter with a comparison operator (>, >=, <, <=) and a date OR with a range operator (..) between\
                     two dates, following ISO-8601 format. Examples:\n* `>=2020-10-12T09:35:06.13045+01:00` \
                     \n * `2020-10-12T00:00:00..2020-11-22T00:00:00`.'
    )
    is_reviewed = graphene.Boolean(
        required=False,
        description='Filters individuals by whether they have been marked as reviewed.'
    )
    last_reviewed = graphene.String(
        required=False,
        description='Filter with a comparison operator (>, >=, <, <=) and a date OR with a range operator (..) between\
                     two dates, following ISO-8601 format. Examples:\n* `>=2020-10-12T09:35:06.13045+01:00` \
                     \n * `2020-10-12T00:00:00..2020-11-22T00:00:00`.'
    )


class TransactionFilterType(graphene.InputObjectType):
    tuid = graphene.String(
        required=False,
        description='Find a transaction using its unique id.'
    )
    name = graphene.String(
        required=False,
        description='Find a transaction using its name.'
    )
    is_closed = graphene.Boolean(
        required=False,
        description='Filter transactions by whether they are closed.'
    )
    from_date = graphene.DateTime(
        required=False,
        description='Find transactions created after a date, following ISO-8601 format. For example, `2020-04-22T00:00:00Z`.'
    )
    to_date = graphene.DateTime(
        required=False,
        description='Find transactions created before a date, following ISO-8601 format. For example, `2020-04-22T00:00:00Z`.'
    )
    authored_by = graphene.String(
        required=False,
        description='Filter transactions using the username of their author.'
    )


class OperationFilterType(graphene.InputObjectType):
    ouid = graphene.String(
        required=False,
        description='Find an operation using its unique id.'
    )
    op_type = graphene.String(
        required=False,
        description='Filter operations by their type: `ADD`, `DELETE` or `UPDATE`.'
    )
    entity_type = graphene.String(
        required=False,
        description='Filter by the type of entity involved in the operations, eg. `individual`, `profile`, `enrollment`.'
    )
    target = graphene.String(
        required=False,
        description='Filter by the argument which the operation is directed to.'
    )
    from_date = graphene.DateTime(
        required=False,
        description='Find operations created after a date, following ISO-8601 format. For example, `2020-04-22T00:00:00Z`.'
    )
    to_date = graphene.DateTime(
        required=False,
        description='Find operations created before a date, following ISO-8601 format. For example, `2020-04-22T00:00:00Z`.'
    )


class RecommendationFilterType(graphene.InputObjectType):
    is_applied = graphene.Boolean(
        required=False,
        description='Filter recommendations by their status.'
    )


class ImporterTasksFilterType(graphene.InputObjectType):
    backend = graphene.String(
        required=False,
        description='Name of the backend importer of identities.'
    )


class ScheduledTasksFilterType(graphene.InputObjectType):
    backend = graphene.String(
        required=False,
        description='Name of the backend importer of identities.'
    )
    job_type = graphene.String(
        required=False,
        description='Name of the scheduled job: `affiliate`, `unify` or `import_identities`.'
    )


class AbstractPaginatedType(graphene.ObjectType):

    @classmethod
    def create_paginated_result(cls, query, page=1,
                                page_size=settings.SORTINGHAT_API_PAGE_SIZE):
        paginator = Paginator(query, page_size)
        result = paginator.page(page)

        entities = result.object_list

        page_info = PaginationType(
            page=result.number,
            page_size=page_size,
            num_pages=paginator.num_pages,
            has_next=result.has_next(),
            has_prev=result.has_previous(),
            start_index=result.start_index(),
            end_index=result.end_index(),
            total_results=paginator.count
        )

        return cls(entities=entities, page_info=page_info)


class CountryPaginatedType(AbstractPaginatedType):
    entities = graphene.List(CountryType, description='A list of countries.')
    page_info = graphene.Field(PaginationType, description='Information to aid in pagination.')


class OrganizationPaginatedType(AbstractPaginatedType):
    entities = graphene.List(OrganizationType, description='A list of organizations.')
    page_info = graphene.Field(PaginationType, description='Information to aid in pagination.')


class TeamPaginatedType(AbstractPaginatedType):
    entities = graphene.List(TeamType, description='A list of teams.')
    page_info = graphene.Field(PaginationType, description='Information to aid in pagination.')


class IdentityPaginatedType(AbstractPaginatedType):
    entities = graphene.List(IndividualType, description='A list of identities.')
    page_info = graphene.Field(PaginationType, description='Information to aid in pagination.')


class TransactionPaginatedType(AbstractPaginatedType):
    entities = graphene.List(TransactionType, description='A list of transactions.')
    page_info = graphene.Field(PaginationType, description='Information to aid in pagination.')


class OperationPaginatedType(AbstractPaginatedType):
    entities = graphene.List(OperationType, description='A list of operations.')
    page_info = graphene.Field(PaginationType, description='Information to aid in pagination.')


class JobPaginatedType(AbstractPaginatedType):
    entities = graphene.List(JobType, description='A list of jobs.')
    page_info = graphene.Field(PaginationType, description='Information to aid in pagination.')


class RecommenderExclusionTermPaginatedType(AbstractPaginatedType):
    entities = graphene.List(RecommenderExclusionTermType, description='A list of recommender exclusion terms.')
    page_info = graphene.Field(PaginationType, description='Information to aid in pagination.')


class RecommendedAffiliationPaginatedType(AbstractPaginatedType):
    entities = graphene.List(RecommendedAffiliationType, description='A list of recommended affiliations.')
    page_info = graphene.Field(PaginationType, description='Information to aid in pagination.')


class RecommendedMergePaginatedType(AbstractPaginatedType):
    entities = graphene.List(RecommendedMergeType, description='A list of recommended identities matches.')
    page_info = graphene.Field(PaginationType, description='Information to aid in pagination.')


class RecommendedGenderPaginatedType(AbstractPaginatedType):
    entities = graphene.List(RecommendedGenderType, description='A list of gender recommendations from individuals.')
    page_info = graphene.Field(PaginationType, description='Information to aid in pagination.')


class ScheduledTaskPaginatedType(AbstractPaginatedType):
    entities = graphene.List(ScheduledTaskType, description='A list of scheduled jobs.')
    page_info = graphene.Field(PaginationType, description='Information to aid in pagination.')


class AddOrganization(graphene.Mutation):
    class Arguments:
        name = graphene.String()

    organization = graphene.Field(lambda: OrganizationType)

    @check_permissions(['core.add_organization'])
    def mutate(self, info, name):
        user = info.context.user
        tenant = get_db_tenant()
        ctx = SortingHatContext(user=user, tenant=tenant)

        org = add_organization(ctx, name)

        return AddOrganization(
            organization=org
        )


class DeleteOrganization(graphene.Mutation):
    class Arguments:
        name = graphene.String()

    organization = graphene.Field(lambda: OrganizationType)

    @check_permissions(['core.delete_organization'])
    def mutate(self, info, name):
        user = info.context.user
        tenant = get_db_tenant()
        ctx = SortingHatContext(user=user, tenant=tenant)

        org = delete_organization(ctx, name)

        return DeleteOrganization(
            organization=org
        )


class AddTeam(graphene.Mutation):
    class Arguments:
        team_name = graphene.String()
        organization = graphene.String()
        parent_name = graphene.String()

    team = graphene.Field(lambda: TeamType)

    @check_permissions(['core.add_team'])
    def mutate(self, info, team_name, organization=None, parent_name=None):
        user = info.context.user
        tenant = get_db_tenant()
        ctx = SortingHatContext(user=user, tenant=tenant)

        team = add_team(ctx, team_name, organization, parent_name)

        return AddTeam(
            team=team
        )


class DeleteTeam(graphene.Mutation):
    class Arguments:
        team_name = graphene.String()
        organization = graphene.String()

    team = graphene.Field(lambda: TeamType)

    @check_permissions(['core.delete_team'])
    def mutate(self, info, team_name, organization=None):
        user = info.context.user
        tenant = get_db_tenant()
        ctx = SortingHatContext(user=user, tenant=tenant)

        team = delete_team(ctx, team_name, organization)

        return DeleteTeam(
            team=team
        )


class AddDomain(graphene.Mutation):
    class Arguments:
        organization = graphene.String()
        domain = graphene.String()
        is_top_domain = graphene.Boolean()

    domain = graphene.Field(lambda: DomainType)

    @check_permissions(['core.add_domain'])
    def mutate(self, info, organization, domain, is_top_domain=False):
        user = info.context.user
        tenant = get_db_tenant()
        ctx = SortingHatContext(user=user, tenant=tenant)

        dom = add_domain(ctx,
                         organization,
                         domain,
                         is_top_domain=is_top_domain)

        return AddDomain(
            domain=dom
        )


class DeleteDomain(graphene.Mutation):
    class Arguments:
        domain = graphene.String()

    domain = graphene.Field(lambda: DomainType)

    @check_permissions(['core.delete_domain'])
    def mutate(self, info, domain):
        user = info.context.user
        tenant = get_db_tenant()
        ctx = SortingHatContext(user=user, tenant=tenant)

        dom = delete_domain(ctx, domain)

        return DeleteDomain(
            domain=dom
        )


class AddAlias(graphene.Mutation):
    class Arguments:
        organization = graphene.String()
        alias = graphene.String()

    alias = graphene.Field(lambda: AliasType)

    @check_permissions(['core.add_alias'])
    def mutate(self, info, organization, alias):
        user = info.context.user
        tenant = get_db_tenant()
        ctx = SortingHatContext(user=user, tenant=tenant)

        als = add_alias(ctx,
                        organization,
                        alias)

        return AddAlias(
            alias=als
        )


class DeleteAlias(graphene.Mutation):
    class Arguments:
        alias = graphene.String()

    alias = graphene.Field(lambda: AliasType)

    @check_permissions(['core.delete_alias'])
    def mutate(self, info, alias):
        user = info.context.user
        tenant = get_db_tenant()
        ctx = SortingHatContext(user=user, tenant=tenant)

        als = delete_alias(ctx, alias)

        return DeleteAlias(
            alias=als
        )


class AddIdentity(graphene.Mutation):
    class Arguments:
        source = graphene.String()
        name = graphene.String()
        email = graphene.String()
        username = graphene.String()
        uuid = graphene.String()

    uuid = graphene.Field(lambda: graphene.String)
    individual = graphene.Field(lambda: IndividualType)

    @check_permissions(['core.add_identity'])
    def mutate(self, info, source,
               name=None, email=None, username=None,
               uuid=None):
        user = info.context.user
        tenant = get_db_tenant()
        ctx = SortingHatContext(user=user, tenant=tenant)

        identity = add_identity(ctx,
                                source,
                                name=name,
                                email=email,
                                username=username,
                                uuid=uuid)
        individual = identity.individual

        return AddIdentity(
            uuid=identity.uuid,
            individual=individual
        )


class DeleteIdentity(graphene.Mutation):
    class Arguments:
        uuid = graphene.String()

    uuid = graphene.Field(lambda: graphene.String)
    individual = graphene.Field(lambda: IndividualType)

    @check_permissions(['core.delete_identity'])
    def mutate(self, info, uuid):
        user = info.context.user
        tenant = get_db_tenant()
        ctx = SortingHatContext(user=user, tenant=tenant)

        individual = delete_identity(ctx, uuid)

        return DeleteIdentity(
            uuid=uuid,
            individual=individual
        )


class Lock(graphene.Mutation):
    class Arguments:
        uuid = graphene.String()

    uuid = graphene.Field(lambda: graphene.String)
    individual = graphene.Field(lambda: IndividualType)

    @check_permissions(['core.change_profile'])
    def mutate(self, info, uuid):
        user = info.context.user
        tenant = get_db_tenant()
        ctx = SortingHatContext(user=user, tenant=tenant)

        individual = lock(ctx, uuid)

        return Lock(
            uuid=uuid,
            individual=individual
        )


class Unlock(graphene.Mutation):
    class Arguments:
        uuid = graphene.String()

    uuid = graphene.Field(lambda: graphene.String)
    individual = graphene.Field(lambda: IndividualType)

    @check_permissions(['core.change_profile'])
    def mutate(self, info, uuid):
        user = info.context.user
        tenant = get_db_tenant()
        ctx = SortingHatContext(user=user, tenant=tenant)

        individual = unlock(ctx, uuid)

        return Unlock(
            uuid=uuid,
            individual=individual
        )


class UpdateProfile(graphene.Mutation):
    class Arguments:
        uuid = graphene.String()
        data = ProfileInputType()

    uuid = graphene.Field(lambda: graphene.String)
    individual = graphene.Field(lambda: IndividualType)

    @check_permissions(['core.change_profile'])
    def mutate(self, info, uuid, data):
        user = info.context.user
        tenant = get_db_tenant()
        ctx = SortingHatContext(user=user, tenant=tenant)

        individual = update_profile(ctx, uuid, **data)

        return UpdateProfile(
            uuid=individual.mk,
            individual=individual
        )


class MoveIdentity(graphene.Mutation):
    class Arguments:
        from_uuid = graphene.String()
        to_uuid = graphene.String()

    uuid = graphene.Field(lambda: graphene.String)
    individual = graphene.Field(lambda: IndividualType)

    @check_permissions(['core.change_individual'])
    def mutate(self, info, from_uuid, to_uuid):
        user = info.context.user
        tenant = get_db_tenant()
        ctx = SortingHatContext(user=user, tenant=tenant)

        individual = move_identity(ctx, from_uuid, to_uuid)

        return MoveIdentity(
            uuid=individual.mk,
            individual=individual
        )


class Merge(graphene.Mutation):
    class Arguments:
        from_uuids = graphene.List(graphene.String)
        to_uuid = graphene.String()

    uuid = graphene.Field(lambda: graphene.String)
    individual = graphene.Field(lambda: IndividualType)

    @check_permissions(['core.change_individual'])
    def mutate(self, info, from_uuids, to_uuid):
        user = info.context.user
        tenant = get_db_tenant()
        ctx = SortingHatContext(user=user, tenant=tenant)

        individual = merge(ctx, from_uuids, to_uuid)

        return Merge(
            uuid=individual.mk,
            individual=individual
        )


class UnmergeIdentities(graphene.Mutation):
    class Arguments:
        uuids = graphene.List(graphene.String)

    uuids = graphene.Field(lambda: graphene.List(graphene.String))
    individuals = graphene.Field(lambda: graphene.List(IndividualType))

    @check_permissions(['core.change_individual'])
    def mutate(self, info, uuids):
        user = info.context.user
        tenant = get_db_tenant()
        ctx = SortingHatContext(user=user, tenant=tenant)

        individuals = unmerge_identities(ctx, uuids)
        uuids = [individual.mk for individual in individuals]

        return UnmergeIdentities(
            uuids=uuids,
            individuals=individuals
        )


class Enroll(graphene.Mutation):
    class Arguments:
        uuid = graphene.String()
        group = graphene.String()
        parent_org = graphene.String(required=False)
        from_date = graphene.DateTime(required=False)
        to_date = graphene.DateTime(required=False)
        force = graphene.Boolean(required=False)

    uuid = graphene.Field(lambda: graphene.String)
    individual = graphene.Field(lambda: IndividualType)

    @check_permissions(['core.add_enrollment'])
    def mutate(self, info, uuid, group,
               parent_org=None,
               from_date=None, to_date=None,
               force=False):
        user = info.context.user
        tenant = get_db_tenant()
        ctx = SortingHatContext(user=user, tenant=tenant)

        individual = enroll(ctx, uuid, group, parent_org=parent_org,
                            from_date=from_date, to_date=to_date,
                            force=force)
        return Enroll(
            uuid=individual.mk,
            individual=individual
        )


class Withdraw(graphene.Mutation):
    class Arguments:
        uuid = graphene.String()
        group = graphene.String()
        parent_org = graphene.String(required=False)
        from_date = graphene.DateTime(required=False)
        to_date = graphene.DateTime(required=False)

    uuid = graphene.Field(lambda: graphene.String)
    individual = graphene.Field(lambda: IndividualType)

    @check_permissions(['core.delete_enrollment'])
    def mutate(self, info, uuid, group, parent_org=None,
               from_date=None, to_date=None):
        user = info.context.user
        tenant = get_db_tenant()
        ctx = SortingHatContext(user=user, tenant=tenant)

        individual = withdraw(ctx, uuid, group, parent_org=parent_org,
                              from_date=from_date, to_date=to_date)
        return Withdraw(
            uuid=individual.mk,
            individual=individual
        )


class UpdateEnrollment(graphene.Mutation):
    class Arguments:
        uuid = graphene.String()
        group = graphene.String()
        from_date = graphene.DateTime()
        to_date = graphene.DateTime()
        new_from_date = graphene.DateTime(required=False)
        new_to_date = graphene.DateTime(required=False)
        parent_org = graphene.String(required=False)
        force = graphene.Boolean(required=False)

    uuid = graphene.Field(lambda: graphene.String)
    individual = graphene.Field(lambda: IndividualType)

    @check_permissions(['core.change_enrollment'])
    def mutate(self, info, uuid, group,
               from_date, to_date,
               new_from_date=None, new_to_date=None,
               parent_org=None, force=True):
        user = info.context.user
        tenant = get_db_tenant()
        ctx = SortingHatContext(user=user, tenant=tenant)

        individual = update_enrollment(ctx, uuid, group,
                                       parent_org=parent_org,
                                       from_date=from_date,
                                       to_date=to_date,
                                       new_from_date=new_from_date,
                                       new_to_date=new_to_date,
                                       force=force)
        return UpdateEnrollment(
            uuid=individual.mk,
            individual=individual
        )


class RecommendAffiliations(graphene.Mutation):
    class Arguments:
        uuids = graphene.List(graphene.String,
                              required=False)
        last_modified = graphene.DateTime(required=False)

    job_id = graphene.Field(lambda: graphene.String)

    @check_permissions(['core.execute_job'])
    @check_auth
    def mutate(self, info, uuids=None, last_modified=MIN_PERIOD_DATE):
        user = info.context.user
        tenant = get_db_tenant()
        ctx = SortingHatContext(user=user, tenant=tenant)

        job = get_tenant_queue(tenant).enqueue(recommend_affiliations,
                                               ctx, uuids, last_modified,
                                               job_timeout=-1,
                                               result_ttl=DEFAULT_JOB_RESULT_TTL,
                                               failure_ttl=DEFAULT_JOB_RESULT_TTL)

        return RecommendAffiliations(
            job_id=job.id
        )


class RecommendMatches(graphene.Mutation):
    class Arguments:
        source_uuids = graphene.List(graphene.String,
                                     required=False)
        target_uuids = graphene.List(graphene.String,
                                     required=False)
        criteria = graphene.List(graphene.String)
        verbose = graphene.Boolean(required=False)
        exclude = graphene.Boolean(required=False)
        strict = graphene.Boolean(required=False)
        match_source = graphene.Boolean(required=False)
        last_modified = graphene.DateTime(required=False)
        guess_github_user = graphene.Boolean(required=False)

    job_id = graphene.Field(lambda: graphene.String)

    @check_permissions(['core.execute_job'])
    @check_auth
    def mutate(self, info, criteria,
               source_uuids=None, target_uuids=None,
               exclude=True, verbose=False, strict=True,
               match_source=False, guess_github_user=False,
               last_modified=MIN_PERIOD_DATE):
        user = info.context.user
        tenant = get_db_tenant()
        ctx = SortingHatContext(user=user, tenant=tenant)

        if match_source and 'username' not in criteria:
            raise InvalidValueError(msg='Match source requires username criteria.')

        job = get_tenant_queue(tenant).enqueue(recommend_matches,
                                               ctx,
                                               source_uuids,
                                               target_uuids,
                                               criteria,
                                               exclude,
                                               verbose,
                                               strict,
                                               match_source,
                                               guess_github_user,
                                               last_modified,
                                               job_timeout=-1,
                                               result_ttl=DEFAULT_JOB_RESULT_TTL,
                                               failure_ttl=DEFAULT_JOB_RESULT_TTL)

        return RecommendMatches(
            job_id=job.id
        )


class RecommendGender(graphene.Mutation):
    class Arguments:
        uuids = graphene.List(graphene.String)
        exclude = graphene.Boolean(required=False)
        no_strict_matching = graphene.Boolean(required=False)

    job_id = graphene.Field(lambda: graphene.String)

    @check_permissions(['core.execute_job'])
    @check_auth
    def mutate(self, info, uuids=None, exclude=True, no_strict_matching=False):
        user = info.context.user
        tenant = get_db_tenant()
        ctx = SortingHatContext(user=user, tenant=tenant)

        job = get_tenant_queue(tenant).enqueue(recommend_gender,
                                               ctx, uuids,
                                               exclude, no_strict_matching,
                                               job_timeout=-1,
                                               result_ttl=DEFAULT_JOB_RESULT_TTL,
                                               failure_ttl=DEFAULT_JOB_RESULT_TTL)

        return RecommendGender(
            job_id=job.id
        )


class Affiliate(graphene.Mutation):
    class Arguments:
        uuids = graphene.List(graphene.String,
                              required=False)
        last_modified = graphene.DateTime(required=False)

    job_id = graphene.Field(lambda: graphene.String)

    @check_permissions(['core.execute_job'])
    @check_auth
    def mutate(self, info, uuids=None, last_modified=MIN_PERIOD_DATE):
        user = info.context.user
        tenant = get_db_tenant()
        ctx = SortingHatContext(user=user, tenant=tenant)

        job = get_tenant_queue(tenant).enqueue(affiliate, ctx, uuids,
                                               last_modified,
                                               job_timeout=-1,
                                               result_ttl=DEFAULT_JOB_RESULT_TTL,
                                               failure_ttl=DEFAULT_JOB_RESULT_TTL)

        return Affiliate(
            job_id=job.id
        )


class Unify(graphene.Mutation):
    class Arguments:
        source_uuids = graphene.List(graphene.String,
                                     required=False)
        target_uuids = graphene.List(graphene.String,
                                     required=False)
        criteria = graphene.List(graphene.String)
        exclude = graphene.Boolean(required=False)
        strict = graphene.Boolean(required=False)
        match_source = graphene.Boolean(required=False)
        guess_github_user = graphene.Boolean(required=False)
        last_modified = graphene.DateTime(required=False)

    job_id = graphene.Field(lambda: graphene.String)

    @check_permissions(['core.execute_job'])
    @check_auth
    def mutate(self, info, criteria,
               source_uuids=None, target_uuids=None,
               exclude=True, strict=True,
               match_source=False,
               guess_github_user=False,
               last_modified=MIN_PERIOD_DATE):
        user = info.context.user
        tenant = get_db_tenant()
        ctx = SortingHatContext(user=user, tenant=tenant)

        if match_source and 'username' not in criteria:
            raise InvalidValueError(msg='Match source requires username criteria.')

        job = get_tenant_queue(tenant).enqueue(unify,
                                               ctx,
                                               criteria,
                                               source_uuids,
                                               target_uuids,
                                               exclude,
                                               strict,
                                               match_source,
                                               guess_github_user,
                                               last_modified,
                                               job_timeout=-1,
                                               result_ttl=DEFAULT_JOB_RESULT_TTL,
                                               failure_ttl=DEFAULT_JOB_RESULT_TTL)

        return Unify(
            job_id=job.id
        )


class Genderize(graphene.Mutation):
    class Arguments:
        uuids = graphene.List(graphene.String)
        exclude = graphene.Boolean(required=False)
        no_strict_matching = graphene.Boolean(required=False)

    job_id = graphene.Field(lambda: graphene.String)

    @check_permissions(['core.execute_job'])
    @check_auth
    def mutate(self, info, uuids=None, exclude=True, no_strict_matching=False):
        user = info.context.user
        tenant = get_db_tenant()
        ctx = SortingHatContext(user=user, tenant=tenant)

        job = get_tenant_queue(tenant).enqueue(genderize, ctx, uuids,
                                               exclude, no_strict_matching,
                                               job_timeout=-1,
                                               result_ttl=DEFAULT_JOB_RESULT_TTL,
                                               failure_ttl=DEFAULT_JOB_RESULT_TTL)

        return Genderize(
            job_id=job.id
        )


class AddRecommenderExclusionTerm(graphene.Mutation):
    class Arguments:
        term = graphene.String()

    exclusion = graphene.Field(lambda: RecommenderExclusionTermType)

    @check_permissions(['core.add_recommenderexclusionterm'])
    def mutate(self, info, term):
        user = info.context.user
        tenant = get_db_tenant()
        ctx = SortingHatContext(user=user, tenant=tenant)

        rel = add_recommender_exclusion_term(ctx, term)

        return AddRecommenderExclusionTerm(
            exclusion=rel
        )


class DeleteRecommenderExclusionTerm(graphene.Mutation):
    class Arguments:
        term = graphene.String()

    exclusion = graphene.Field(lambda: RecommenderExclusionTermType)

    @check_permissions(['core.delete_recommenderexclusionterm'])
    def mutate(self, info, term):
        user = info.context.user
        tenant = get_db_tenant()
        ctx = SortingHatContext(user=user, tenant=tenant)

        rel = delete_recommend_exclusion_term(ctx, term)

        return DeleteRecommenderExclusionTerm(
            exclusion=rel
        )


class ManageMergeRecommendation(graphene.Mutation):
    class Arguments:
        recommendation_id = graphene.Int()
        apply = graphene.Boolean()

    applied = graphene.Boolean()

    @check_permissions(['core.change_mergerecommendation'])
    def mutate(self, info, recommendation_id, apply):
        user = info.context.user
        tenant = get_db_tenant()
        ctx = SortingHatContext(user=user, tenant=tenant)

        recommendation = MergeRecommendation.objects.get(id=int(recommendation_id))
        to_indiv = recommendation.individual1
        from_indiv = recommendation.individual2
        if apply:
            # Update related individual removed
            q = (Q(individual1=from_indiv.mk) | Q(individual2=from_indiv.mk)) & Q(applied=None)
            for rec in MergeRecommendation.objects.filter(q):
                if rec.individual1 == from_indiv:
                    key = 'individual1'
                else:
                    key = 'individual2'
                try:
                    setattr(rec, key, to_indiv)
                    rec.save()
                except IntegrityError:
                    rec.delete()

            try:
                merge(ctx, [from_indiv.mk], to_indiv.mk)
            except EqualIndividualError:
                pass
            # Can't keep a recommendation in which one individual is missing
            recommendation.delete()
        else:
            recommendation.applied = False
            recommendation.save()

        return ManageMergeRecommendation(
            applied=apply
        )


class DeleteMergeRecommendations(graphene.Mutation):
    deleted = graphene.Boolean()

    @check_permissions(['core.delete_mergerecommendation'])
    def mutate(self, info):
        user = info.context.user
        tenant = get_db_tenant()
        ctx = SortingHatContext(user=user, tenant=tenant)

        rec = delete_merge_recommendations(ctx)

        return DeleteMergeRecommendations(
            deleted=True
        )


class ManageAffiliationRecommendation(graphene.Mutation):
    class Arguments:
        recommendation_id = graphene.Int()
        apply = graphene.Boolean()

    applied = graphene.Boolean()

    @check_permissions(['core.change_affiliationrecommendation'])
    def mutate(self, info, recommendation_id, apply):
        user = info.context.user
        tenant = get_db_tenant()
        ctx = SortingHatContext(user=user, tenant=tenant)

        recommendation = AffiliationRecommendation.objects.get(id=int(recommendation_id))
        if apply:
            enroll(ctx, recommendation.individual.mk, recommendation.organization.name)

        recommendation.applied = apply
        recommendation.save()

        return ManageAffiliationRecommendation(
            applied=apply
        )


class ManageGenderRecommendation(graphene.Mutation):
    class Arguments:
        recommendation_id = graphene.Int()
        apply = graphene.Boolean()

    applied = graphene.Boolean()

    @check_permissions(['core.change_genderrecommendation'])
    def mutate(self, info, recommendation_id, apply):
        user = info.context.user
        tenant = get_db_tenant()
        ctx = SortingHatContext(user=user, tenant=tenant)

        recommendation = GenderRecommendation.objects.get(id=int(recommendation_id))

        if apply:
            update_profile(ctx,
                           recommendation.individual.mk,
                           gender=recommendation.gender,
                           gender_acc=recommendation.accuracy)

        recommendation.applied = apply
        recommendation.save()

        return ManageGenderRecommendation(
            applied=apply
        )


class ImportIdentities(graphene.Mutation):
    class Arguments:
        backend = graphene.String()
        url = graphene.String()
        params = graphene.JSONString(required=False)

    job_id = graphene.Field(lambda: graphene.String)

    @check_permissions(['core.execute_job'])
    def mutate(self, info, backend, url, params=None):
        user = info.context.user
        tenant = get_db_tenant()
        ctx = SortingHatContext(user=user, tenant=tenant)

        job = get_tenant_queue(tenant).enqueue(import_identities, ctx,
                                               backend, url, params,
                                               job_timeout=-1,
                                               result_ttl=DEFAULT_JOB_RESULT_TTL,
                                               failure_ttl=DEFAULT_JOB_RESULT_TTL)

        return ImportIdentities(
            job_id=job.id
        )


class MergeOrganizations(graphene.Mutation):
    class Arguments:
        from_org = graphene.String()
        to_org = graphene.String()

    organization = graphene.Field(lambda: OrganizationType)

    @check_permissions(['core.change_organization'])
    def mutate(self, info, from_org, to_org):
        user = info.context.user
        tenant = get_db_tenant()
        ctx = SortingHatContext(user=user, tenant=tenant)

        organization = merge_organizations(ctx, from_org, to_org)

        return MergeOrganizations(
            organization=organization
        )


class ScheduleTask(graphene.Mutation):
    class Arguments:
        job = graphene.String()
        interval = graphene.Int()
        params = graphene.JSONString(required=False)

    task = graphene.Field(lambda: ScheduledTaskType)

    @check_permissions(['core.add_scheduledtask'])
    def mutate(self, info, job, interval, params=None):
        user = info.context.user
        tenant = get_db_tenant()
        ctx = SortingHatContext(user=user, tenant=tenant)

        task = create_scheduled_task(ctx, job, interval, params)

        return ScheduleTask(
            task=task
        )


class DeleteScheduledTask(graphene.Mutation):
    class Arguments:
        task_id = graphene.ID()

    deleted = graphene.Boolean()

    @check_permissions(['core.delete_scheduledtask'])
    def mutate(self, info, task_id):
        user = info.context.user
        tenant = get_db_tenant()
        ctx = SortingHatContext(user=user, tenant=tenant)

        task = delete_scheduled_task(ctx, task_id)

        if task.job_id:
            job = find_job(task.job_id, tenant)
            if job:
                job.cancel()

        return DeleteScheduledTask(
            deleted=True
        )


class UpdateScheduledTask(graphene.Mutation):
    class Arguments:
        task_id = graphene.ID()
        data = ScheduledTaskInputType()

    task = graphene.Field(lambda: ScheduledTaskType)

    @check_permissions(['core.change_scheduledtask'])
    def mutate(self, info, task_id, data):
        user = info.context.user
        tenant = get_db_tenant()
        ctx = SortingHatContext(user=user, tenant=tenant)

        task = update_scheduled_task(ctx, task_id, **data)
        if task.job_type == 'affiliate':
            job_fn = affiliate
        elif task.job_type == 'unify':
            job_fn = unify
        elif task.job_type == 'import_identities':
            job_fn = import_identities

        # Update next execution time if the interval is updated
        if 'interval' in data:
            new_dt = datetime.datetime.now(datetime.UTC) \
                + datetime.timedelta(minutes=task.interval)
            if task.scheduled_datetime and task.scheduled_datetime > new_dt:
                if task.job_id:
                    job = find_job(task.job_id, tenant)
                    if job:
                        job.cancel()
                schedule_task(ctx, job_fn, task, new_dt, **task.args)

        return UpdateScheduledTask(
            task=task
        )


class Review(graphene.Mutation):
    class Arguments:
        uuid = graphene.String()

    uuid = graphene.Field(lambda: graphene.String)
    individual = graphene.Field(lambda: IndividualType)

    @check_permissions(['core.change_profile'])
    def mutate(self, info, uuid):
        user = info.context.user
        tenant = get_db_tenant()
        ctx = SortingHatContext(user=user, tenant=tenant)

        individual = review(ctx, uuid)

        return Review(
            uuid=uuid,
            individual=individual
        )


class SortingHatQuery:

    countries = graphene.Field(
        CountryPaginatedType,
        page_size=graphene.Int(),
        page=graphene.Int(),
        filters=CountryFilterType(required=False),
        description='Find countries.'
    )
    organizations = graphene.Field(
        OrganizationPaginatedType,
        page_size=graphene.Int(),
        page=graphene.Int(),
        filters=OrganizationFilterType(required=False),
        order_by=graphene.String(required=False),
        description='Find organizations.'
    )
    teams = graphene.Field(
        TeamPaginatedType,
        page_size=graphene.Int(),
        page=graphene.Int(),
        filters=TeamFilterType(required=False),
        description='Find teams.'
    )
    groups = graphene.Field(
        TeamPaginatedType,
        page_size=graphene.Int(),
        page=graphene.Int(),
        filters=GroupFilterType(required=False),
        description='Find groups that are not linked to organizations.'
    )
    individuals = graphene.Field(
        IdentityPaginatedType,
        page_size=graphene.Int(),
        page=graphene.Int(),
        filters=IdentityFilterType(required=False),
        order_by=graphene.String(required=False),
        description='Find individuals.'
    )
    transactions = graphene.Field(
        TransactionPaginatedType,
        page_size=graphene.Int(),
        page=graphene.Int(),
        filters=TransactionFilterType(required=False),
        description='Find transactions.'
    )
    operations = graphene.Field(
        OperationPaginatedType,
        page_size=graphene.Int(),
        page=graphene.Int(),
        filters=OperationFilterType(required=False),
        description='Find operations.'
    )
    job = graphene.Field(
        JobType,
        job_id=graphene.String(),
        description='Find a single job by its id.'
    )
    jobs = graphene.Field(
        JobPaginatedType,
        page_size=graphene.Int(),
        page=graphene.Int(),
        description='Get all jobs.'
    )
    recommender_exclusion_terms = graphene.Field(
        RecommenderExclusionTermPaginatedType,
        page_size=graphene.Int(),
        page=graphene.Int(),
        description='Get all recommender exclusion terms.'
    )
    recommended_affiliations = graphene.Field(
        RecommendedAffiliationPaginatedType,
        page_size=graphene.Int(),
        page=graphene.Int(),
        filters=RecommendationFilterType(required=False),
        description='Get all recommended affiliations.'
    )
    recommended_merge = graphene.Field(
        RecommendedMergePaginatedType,
        page_size=graphene.Int(),
        page=graphene.Int(),
        filters=RecommendationFilterType(required=False),
        description=(
            'Get all identities merge recommendations.'
            ''
            'Call without filters to get all the pending recommendations.'
            'Use the `isApplied` filter with `true` to get applied recommendations'
            'or with `false` to get dismissed ones.'
        )
    )
    recommended_gender = graphene.Field(
        RecommendedGenderPaginatedType,
        page_size=graphene.Int(),
        page=graphene.Int(),
        filters=RecommendationFilterType(required=False),
        description='Get all gender recommendations for the identities.'
    )
    identities_importers_types = graphene.List(
        IdentitiesImporterType,
        description='Get the available identities importers.'
    )
    scheduled_tasks = graphene.Field(
        ScheduledTaskPaginatedType,
        page_size=graphene.Int(),
        page=graphene.Int(),
        filters=ScheduledTasksFilterType(required=False),
        description='Get all scheduled tasks.'
    )

    @check_auth
    def resolve_countries(self, info, filters=None,
                          page=1,
                          page_size=settings.SORTINGHAT_API_PAGE_SIZE):
        query = Country.objects.order_by('code')

        if filters and 'code' in filters:
            query = query.filter(code=filters['code'])
        if filters and 'term' in filters:
            query = query.filter(name__icontains=filters['term'])

        return CountryPaginatedType.create_paginated_result(query,
                                                            page,
                                                            page_size=page_size)

    @check_auth
    def resolve_organizations(self, info, filters=None,
                              page=1,
                              page_size=settings.SORTINGHAT_API_PAGE_SIZE,
                              order_by='name',
                              **kwargs):
        if not order_by:
            order_by = 'name'

        query = Organization.objects.all_organizations().annotate(enrollments_count=Count('enrollments')
                                                                  ).order_by(to_snake_case(order_by))

        if filters and 'name' in filters:
            query = query.distinct().filter(Q(name=filters['name']) | Q(aliases__alias=filters['name']))
        if filters and 'term' in filters:
            search_term = filters['term']
            query = query.filter(Q(name__icontains=search_term) |
                                 Q(name__in=Subquery(Domain.objects
                                                    .filter(domain__icontains=search_term)
                                                    .values_list('organization__name'))) |
                                 Q(name__in=Subquery(Alias.objects
                                                    .filter(alias__icontains=search_term)
                                                    .values_list('organization__name'))))

        return OrganizationPaginatedType.create_paginated_result(query,
                                                                 page,
                                                                 page_size=page_size)

    @check_auth
    def resolve_teams(self, info, filters=None, page=1,
                      page_size=settings.SORTINGHAT_API_PAGE_SIZE, **kwargs):
        if filters:
            query = Team.objects.all_teams().order_by('name')

            # Filter teams that belong to the given organization filter
            if 'organization' in filters:
                # If no other filter is present, only show top level teams of organization
                if not ('name' in filters or 'term' in filters) and 'parent' not in filters:
                    query = Team.objects.team_root_nodes().order_by('name')
                query = query.filter(
                    Q(parent_org__in=Organization.objects.filter(name=filters['organization'])))

            query = apply_team_query_filters(query, filters)
        else:
            # If no filters are given, show all top level teams
            query = Team.objects.team_root_nodes().order_by('name')
        return TeamPaginatedType.create_paginated_result(query, page,
                                                         page_size=page_size)

    @check_auth
    def resolve_groups(self, info, filters=None, page=1,
                       page_size=settings.SORTINGHAT_API_PAGE_SIZE, **kwargs):
        if filters:
            query = Team.objects.all_teams().order_by('name')

            # Filter groups that do not belong to any organization
            query = query.filter(parent_org=None)

            query = apply_team_query_filters(query, filters)
        else:
            # If no filters are given, show all top level groups
            query = Team.objects.groups().order_by('name')
            query = query.filter(parent_org=None)
        return TeamPaginatedType.create_paginated_result(query, page,
                                                         page_size=page_size)

    @check_auth
    def resolve_individuals(self, info, filters=None,
                            page=1,
                            page_size=settings.SORTINGHAT_API_PAGE_SIZE,
                            order_by='mk',
                            **kwargs):
        if filters and 'term' in filters and any(f in filters for f in ('username', 'email', 'name')):
            raise InvalidFilterError(filter_name='term',
                                     msg='it cannot be combined with the username, email or name filters')

        query = Individual.objects.prefetch_related('identities').all()

        if order_by and (order_by in ['-identitiesCount', 'identitiesCount']):
            query = query.annotate(identities_count=Count('identities'))
        elif not order_by:
            order_by = 'mk'

        query = query.order_by(to_snake_case(order_by))

        if filters and 'uuid' in filters:
            indv_uuid = filters['uuid']
            # Search among all the individuals and their identities
            query = query.filter(mk__in=Subquery(Identity.objects
                                                 .filter(Q(uuid=indv_uuid) |
                                                         Q(individual__mk=indv_uuid))
                                                 .values_list('individual__mk')))
        if filters and 'term' in filters:
            search_term = filters['term']
            # Filter matching individuals by their mk and their identities
            query = query.filter(Q(profile__name__icontains=search_term) |
                                 Q(profile__email__icontains=search_term) |
                                 Q(mk__in=Subquery(Identity.objects
                                                   .filter(Q(name__icontains=search_term) |
                                                           Q(email__icontains=search_term) |
                                                           Q(username__icontains=search_term))
                                                   .values_list('individual__mk'))))
        if filters and 'is_locked' in filters:
            query = query.filter(is_locked=filters['is_locked'])
        if filters and 'is_bot' in filters:
            query = query.filter(mk__in=Subquery(Profile.objects
                                                 .filter(is_bot=filters['is_bot'])
                                                 .values_list('individual__mk')))
        if filters and 'gender' in filters:
            query = query.filter(profile__gender=filters['gender'])
        if filters and 'country' in filters:
            country = filters['country']
            query = query.filter(mk__in=Subquery(Profile.objects
                                                 .filter(Q(country__name__icontains=country) |
                                                         Q(country__code=country) |
                                                         Q(country__alpha3=country))
                                                 .values_list('individual__mk')))
        if filters and ('source' in filters or 'username' in filters or
                        'email' in filters or 'name' in filters):
            identity_filters = {}
            if 'source' in filters:
                identity_filters['source'] = filters['source']
            if 'username' in filters:
                identity_filters['username'] = filters['username']
            if 'email' in filters:
                identity_filters['email'] = filters['email']
            if 'name' in filters:
                identity_filters['name'] = filters['name']
            query = query.filter(mk__in=Subquery(Identity.objects
                                                 .filter(**identity_filters)
                                                 .values_list('individual__mk')))
        for field in ('name', 'email', 'username'):
            filter_name = 'empty_' + field
            if not filters or filter_name not in filters:
                continue
            # Identities store missing values as NULL or as empty strings
            identities = Identity.objects.filter(Q(**{field + '__isnull': True}) | Q(**{field: ''}))
            if 'source' in filters:
                identities = identities.filter(source=filters['source'])
            empty_mks = Subquery(identities.values_list('individual__mk'))
            if filters[filter_name]:
                query = query.filter(mk__in=empty_mks)
            else:
                query = query.exclude(mk__in=empty_mks)
        if filters and 'enrollment' in filters:
            query = query.filter(mk__in=Subquery(Enrollment.objects
                                                 .filter(group__name=filters['enrollment'])
                                                 .values_list('individual__mk')))
            if 'enrollment_parent_org' in filters:
                query = query.filter(mk__in=Subquery(Enrollment.objects
                                                     .filter(group__parent_org__name=filters['enrollment_parent_org'])
                                                     .values_list('individual__mk')))
        if filters and 'enrollment_date' in filters:
            # Accepted date format is ISO 8601, YYYY-MM-DDTHH:MM:SS
            try:
                filter_data = parse_date_filter(filters['enrollment_date'])
            except ValueError as e:
                raise InvalidFilterError(filter_name='enrollment_date', msg=e)
            except InvalidDateError as e:
                raise InvalidFilterError(filter_name='enrollment_date', msg=e)
            date1 = filter_data['date1']
            date2 = filter_data['date2']
            if filter_data['operator']:
                operator = filter_data['operator']
                if operator == '<':
                    query = query.filter(mk__in=Subquery(Enrollment.objects
                                                         .filter(start__lt=date1)
                                                         .values_list('individual__mk')))
                elif operator == '<=':
                    query = query.filter(mk__in=Subquery(Enrollment.objects
                                                         .filter(start__lte=date1)
                                                         .values_list('individual__mk')))
                elif operator == '>':
                    query = query.filter(mk__in=Subquery(Enrollment.objects
                                                         .filter(end__gt=date1)
                                                         .values_list('individual__mk')))
                elif operator == '>=':
                    query = query.filter(mk__in=Subquery(Enrollment.objects
                                                         .filter(end__gte=date1)
                                                         .values_list('individual__mk')))
                elif operator == '..':
                    query = query.filter(mk__in=Subquery(Enrollment.objects
                                                         .filter(start__lte=date2,
                                                                 end__gte=date1)
                                                         .values_list('individual__mk')))
        if filters and 'is_enrolled' in filters:
            query = query.filter(mk__in=Subquery(Individual.objects
                                                 .filter(enrollments__isnull=not filters['is_enrolled'])
                                                 .values_list('mk')))

        if filters and 'last_updated' in filters:
            # Accepted date format is ISO 8601, YYYY-MM-DDTHH:MM:SS
            try:
                filter_data = parse_date_filter(filters['last_updated'])
            except ValueError as e:
                raise InvalidFilterError(filter_name='last_updated', msg=e)
            except InvalidDateError as e:
                raise InvalidFilterError(filter_name='last_updated', msg=e)

            date1 = filter_data['date1']
            date2 = filter_data['date2']
            if filter_data['operator']:
                operator = filter_data['operator']
                if operator == '<':
                    query = query.filter(last_modified__lt=date1)
                elif operator == '<=':
                    query = query.filter(last_modified__lte=date1)
                elif operator == '>':
                    query = query.filter(last_modified__gt=date1)
                elif operator == '>=':
                    query = query.filter(last_modified__gte=date1)
                elif operator == '..':
                    query = query.filter(last_modified__range=(date1, date2))

        if filters and 'is_reviewed' in filters:
            query = query.filter(mk__in=Subquery(Individual.objects
                                                 .filter(last_reviewed__isnull=not filters['is_reviewed'])
                                                 .values_list('mk')))

        if filters and 'last_reviewed' in filters:
            # Accepted date format is ISO 8601, YYYY-MM-DDTHH:MM:SS
            try:
                filter_data = parse_date_filter(filters['last_reviewed'])
            except ValueError as e:
                raise InvalidFilterError(filter_name='last_reviewed', msg=e)
            except InvalidDateError as e:
                raise InvalidFilterError(filter_name='last_reviewed', msg=e)

            date1 = filter_data['date1']
            date2 = filter_data['date2']
            if filter_data['operator']:
                operator = filter_data['operator']
                if operator == '<':
                    query = query.filter(last_reviewed__lt=date1)
                elif operator == '<=':
                    query = query.filter(last_reviewed__lte=date1)
                elif operator == '>':
                    query = query.filter(last_reviewed__gt=date1)
                elif operator == '>=':
                    query = query.filter(last_reviewed__gte=date1)
                elif operator == '..':
                    query = query.filter(last_reviewed__range=(date1, date2))

        return IdentityPaginatedType.create_paginated_result(query,
                                                             page,
                                                             page_size=page_size)

    @check_auth
    def resolve_job(self, info, job_id):
        tenant = get_db_tenant()
        job = find_job(job_id, tenant)

        status = job.get_status()
        job_type = job.func_name.split('.')[-1]
        enqueued_at = job.enqueued_at

        result = None
        errors = None

        if (job.result) and (job_type == 'affiliate'):
            errors = job.result['errors']
            result = [
                AffiliationResultType(uuid=uuid, organizations=orgs)
                for uuid, orgs in job.result['results'].items()
            ]
        elif (job.result) and (job_type == 'recommend_affiliations'):
            result = [
                AffiliationRecommendationType(uuid=uuid, organizations=orgs)
                for uuid, orgs in job.result['results'].items()
            ]
        elif (job.result) and (job_type == 'recommend_matches'):
            result = [
                MatchesRecommendationType(uuid=uuid, matches=matches)
                for uuid, matches in job.result['results'].items()
            ]
        elif (job.result) and (job_type == 'recommend_gender'):
            result = [
                GenderRecommendationType(uuid=uuid,
                                         gender=rec['gender'],
                                         accuracy=rec['accuracy'])
                for uuid, rec in job.result['results'].items()
            ]
        elif (job.result) and (job_type == 'unify'):
            errors = job.result['errors']
            result = [
                UnifyResultType(merged=job.result['results'])
            ]
        elif (job.result) and (job_type == 'genderize'):
            errors = job.result['errors']
            result = [
                GenderizeResultType(uuid=uuid, gender=rec[0], accuracy=rec[1])
                for uuid, rec in job.result['results'].items()
            ]
        elif status == JobStatus.FAILED:
            errors = [job.exc_info]

        return JobType(job_id=job_id,
                       job_type=job_type,
                       status=status,
                       result=result,
                       errors=errors,
                       enqueued_at=enqueued_at)

    @check_auth
    def resolve_jobs(self, info, page=1, page_size=settings.SORTINGHAT_API_PAGE_SIZE):
        tenant = get_db_tenant()
        jobs = get_jobs(tenant)
        result = []

        for job in jobs:
            job_id = job.id
            status = job.get_status()
            job_type = job.func_name.split('.')[-1]
            enqueued_at = job.enqueued_at

            result.append(JobType(job_id=job_id,
                                  job_type=job_type,
                                  status=status,
                                  result=[],
                                  errors=[],
                                  enqueued_at=enqueued_at))

        return JobPaginatedType.create_paginated_result(result,
                                                        page,
                                                        page_size=page_size)

    @check_auth
    def resolve_recommender_exclusion_terms(self, info,
                                            page=1,
                                            page_size=settings.SORTINGHAT_API_PAGE_SIZE):
        query = RecommenderExclusionTerm.objects.order_by('term')

        return RecommenderExclusionTermPaginatedType.create_paginated_result(query,
                                                                             page,
                                                                             page_size=page_size)

    @check_permissions(['core.view_transaction'])
    def resolve_transactions(self, info, filters=None,
                             page=1,
                             page_size=settings.SORTINGHAT_API_PAGE_SIZE,
                             **kwargs):
        query = Transaction.objects.order_by('created_at')

        if filters and 'tuid' in filters:
            query = query.filter(tuid=filters['tuid'])
        if filters and 'name' in filters:
            query = query.filter(name=filters['name'])
        if filters and 'is_closed' in filters:
            query = query.filter(is_closed=filters['isClosed'])
        if filters and 'from_date' in filters:
            query = query.filter(created_at__gte=filters['from_date'])
        if filters and 'to_date' in filters:
            query = query.filter(created_at__lte=filters['to_date'])
        if filters and 'authored_by' in filters:
            query = query.filter(authored_by=filters['authored_by'])

        return TransactionPaginatedType.create_paginated_result(query,
                                                                page,
                                                                page_size=page_size)

    @check_permissions(['core.view_operation'])
    def resolve_operations(self, info, filters=None,
                           page=1,
                           page_size=settings.SORTINGHAT_API_PAGE_SIZE,
                           **kwargs):
        query = Operation.objects.order_by('timestamp')

        if filters and 'ouid' in filters:
            query = query.filter(ouid=filters['ouid'])
        if filters and 'op_type' in filters:
            query = query.filter(op_type=filters['op_type'])
        if filters and 'entity_type' in filters:
            query = query.filter(entity_type=filters['entity_type'])
        if filters and 'target' in filters:
            query = query.filter(target=filters['target'])
        if filters and 'from_date' in filters:
            query = query.filter(timestamp__gte=filters['from_date'])
        if filters and 'to_date' in filters:
            query = query.filter(timestamp__lte=filters['to_date'])

        return OperationPaginatedType.create_paginated_result(query,
                                                              page,
                                                              page_size=page_size)

    @check_auth
    def resolve_recommended_affiliations(self, info, filters=None, page=1,
                                         page_size=settings.SORTINGHAT_API_PAGE_SIZE, **kwargs):
        if filters and 'is_applied' in filters:
            query = AffiliationRecommendation.objects.filter(applied=filters['is_applied'])
        else:
            query = AffiliationRecommendation.objects.filter(applied=None)

        query = query.order_by('created_at')

        return RecommendedAffiliationPaginatedType.create_paginated_result(query,
                                                                           page,
                                                                           page_size=page_size)

    @check_auth
    def resolve_recommended_merge(self, info, filters=None, page=1,
                                  page_size=settings.SORTINGHAT_API_PAGE_SIZE, **kwargs):
        if filters and 'is_applied' in filters:
            query = MergeRecommendation.objects.filter(applied=filters['is_applied'])
        else:
            query = MergeRecommendation.objects.filter(applied=None)

        query = query.annotate(individual_matches_count=Count(
            'individual1__match_recommendation_individual_1',
            filter=Q(individual1__match_recommendation_individual_1__applied=None),
            distinct=True
        ) + Count(
            'individual1__match_recommendation_individual_2',
            filter=Q(individual1__match_recommendation_individual_2__applied=None),
            distinct=True
        ))

        query = query.order_by('-individual_matches_count', 'individual1__mk', 'created_at')

        return RecommendedMergePaginatedType.create_paginated_result(query,
                                                                     page,
                                                                     page_size=page_size)

    @check_auth
    def resolve_recommended_gender(self, info, filters=None, page=1,
                                   page_size=settings.SORTINGHAT_API_PAGE_SIZE, **kwargs):
        if filters and 'is_applied' in filters:
            query = GenderRecommendation.objects.filter(applied=filters['is_applied'])
        else:
            query = GenderRecommendation.objects.filter(applied=None)

        query = query.order_by('created_at')

        return RecommendedGenderPaginatedType.create_paginated_result(query,
                                                                      page,
                                                                      page_size=page_size)

    @check_auth
    def resolve_identities_importers_types(self, info, **kwargs):
        result = []

        backends = find_import_identities_backends()
        for name, backend in backends.items():
            result.append({
                'name': name,
                'args': backend['args']
            })

        return result

    @check_auth
    def resolve_scheduled_tasks(self, info, filters=None, page=1,
                                page_size=settings.SORTINGHAT_API_PAGE_SIZE, **kwargs):

        query = ScheduledTask.objects.order_by('-last_execution')

        if filters and 'backend' in filters:
            query = query.filter(args__backend_name=filters['backend'])
        if filters and 'job_type' in filters:
            query = query.filter(job_type=filters['job_type'])

        return ScheduledTaskPaginatedType.create_paginated_result(query,
                                                                  page,
                                                                  page_size=page_size)


class SortingHatMutation(graphene.ObjectType):
    add_organization = AddOrganization.Field(
        description='Add an organization to the registry.'
    )
    delete_organization = DeleteOrganization.Field(
        description='Remove an organization from the registry. Related information\
        such as domains or enrollments is also removed.'
    )
    add_team = AddTeam.Field(
        description='Add a team to the registry.'
    )
    delete_team = DeleteTeam.Field(
        description='Remove a team from the registry. Related information\
        such as subteams is also removed.'
    )
    add_domain = AddDomain.Field(
        description='Add a new domain to an organization. The new domain is set\
        as a top domain by default. A domain can only be assigned to one organization.'
    )
    delete_domain = DeleteDomain.Field(
        description='Remove a domain from the registry.'
    )
    add_alias = AddAlias.Field(
        description='Add a new alias to an organization. An alias can only be assigned\
        to one organization and cannot share a name with any organization.'
    )
    delete_alias = DeleteAlias.Field(
        description='Remove an alias from the registry.'
    )
    add_identity = AddIdentity.Field(
        description='Add a new identity to the registry. A new individual will be\
        also added and associated to the new identity unless an `uuid` is provided.\
        When `uuid` is set, it creates a new identity associated to the individual\
        defined by this identifier.'
    )
    delete_identity = DeleteIdentity.Field(
        description='Remove an identity from the registry. If the `uuid` also\
        belongs to an individual, this entry and those identities linked to it\
        will be removed too.'
    )
    update_profile = UpdateProfile.Field(
        description='Update an individual profile.'
    )
    move_identity = MoveIdentity.Field(
        description='Shift the identity identified by `from_uuid` to the individual\
        identified by `to_uuid`.'
    )
    lock = Lock.Field(
        description='Lock an individual so it cannot be modified.'
    )
    unlock = Unlock.Field(
        description='Unlock an individual so it can be modified.'
    )
    merge = Merge.Field(
        description='Join a list of individuals, defined in `from_uuid` by any of\
        their valid identities ids, into `to_uuid` individual. Identities and enrollments\
        related to each `from_uuid` will be assigned to `to_uuid`. In addition, each\
        `from_uuid` will be removed from the registry.'
    )
    unmerge_identities = UnmergeIdentities.Field(
        description='Separate a list of `uuid` identities, creating an individual for each one.'
    )
    enroll = Enroll.Field(
        description='Enroll an individual in an organization. Existing enrollments\
        for the same individual and organization which overlap with the new period\
        will be merged into a single enrollment. Use the organization name for the\
        `group` argument. The opposite action to Enroll is Withdraw.'
    )
    withdraw = Withdraw.Field(
        description='Withdraw an individual identified by `uuid` from the given\
        `organization` during the given period of time. The opposite action to Withdraw\
        is Enroll.'
    )
    update_enrollment = UpdateEnrollment.Field(
        description='Update one or more enrollments from an individual given a new\
        date range. By default, `force` is set to `true`. In case any of the new\
        dates are missing, the former value for that date will be preserved.'
    )
    recommend_affiliations = RecommendAffiliations.Field(
        description='Recommend organizations for a list of individuals based on their emails.'
    )
    recommend_matches = RecommendMatches.Field(
        description='Recommend identity matches for a list of individuals based\
        on a list of criteria composed by `email`, `name` and/or `username`.'
    )
    recommend_gender = RecommendGender.Field(
        description='Recommend genders for a list of individuals based on their names\
        using the genderize.io API. `noStrictMatching` disables strict name validation.'
    )
    affiliate = Affiliate.Field(
        description='Affiliate a set of individuals using recommendations.'
    )
    unify = Unify.Field(
        description='Unify a set of individuals by merging them using matching recommendations.'
    )
    genderize = Genderize.Field(
        description='Autocomplete the gender information of a set of individuals\
        using genderize.io recommendations. `noStrictMatching` disables strict name validation.'
    )
    add_recommender_exclusion_term = AddRecommenderExclusionTerm.Field(
        description='Add a recommender exclusion to the registry.'
    )
    delete_recommender_exclusion_term = DeleteRecommenderExclusionTerm.Field(
        description='Remove a recommender exclusion from the registry.'
    )
    manage_merge_recommendation = ManageMergeRecommendation.Field(
        description='Manage a matching recommendation between identities.'
    )
    manage_affiliation_recommendation = ManageAffiliationRecommendation.Field(
        description='Manage an affiliation recommendation for an identity.'
    )
    manage_gender_recommendation = ManageGenderRecommendation.Field(
        description='Manage a gender recommendation.'
    )
    import_identities = ImportIdentities.Field(
        description='Import identities from a supported backend.'
    )
    merge_organizations = MergeOrganizations.Field(
        description='Merge one organization into another. The domains, teams and\
        affiliations from the origin organization will be assigned to the target\
        organization and the origin organization will be deleted.'
    )
    schedule_task = ScheduleTask.Field(
        description='Create a periodic task to run a job every `interval` minutes.\
        Only the `affiliate`, `unify` and `import_identities` jobs can be scheduled.'
    )
    delete_scheduled_task = DeleteScheduledTask.Field(
        description='Delete a periodic task.'
    )
    update_scheduled_task = UpdateScheduledTask.Field(
        description='Update a periodic task.'
    )
    delete_merge_recommendations = DeleteMergeRecommendations.Field(
        description='Remove all unapplied merge recommendations.'
    )
    review = Review.Field(
        description='Mark an individual as reviewed on the current date.'
    )

    # JWT authentication
    token_auth = graphql_jwt.ObtainJSONWebToken.Field()
    verify_token = graphql_jwt.Verify.Field(description='Verify a JSON Web Token.')
    refresh_token = graphql_jwt.Refresh.Field(description='Refresh a JSON Web Token.')


def apply_team_query_filters(query, filters):
    """Apply filters to queryset containing Team objects.

    This method takes in the passed queryset and applies the `name`, `term`
    and `parent` filters to it.

    :param query: a queryset of Team objects
    :param filters: a dictionary of filters and their values

    :returns: a filtered queryset
    """
    # Filter teams that are subteams of the parent filter value
    if 'parent' in filters:
        query = query.filter(name=filters['parent'])
        if query:
            query = query.first().get_children()

    # Filter by 'name' or 'term'
    if 'name' in filters:
        query = query.filter(name=filters['name'])
    if 'term' in filters:
        query = query.filter(name__icontains=filters['term'])

    return query
