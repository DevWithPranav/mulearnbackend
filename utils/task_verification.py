"""
Shared helpers for IG Lead task authorization, Cluster Lead scoping,
audit logging (SystemActionLog), and task verification notifications.
"""
import logging

from django.db.models import Case, CharField, Exists, OuterRef, Q, Value, When

from api.notification.notifications_utils import NotificationUtils
from db.mentor import SystemActionLog
from db.skill import TaskSkillLink
from db.task import InterestGroup, TaskList
from db.user import User, UserRoleLink
from utils.types import InterestGroupStatus, RoleType

logger = logging.getLogger(__name__)

_IG_LEAD_SUFFIX = RoleType.IG_LEAD_ROLE("")
_CLUSTER_LEAD_SUFFIX = RoleType.IG_CLUSTER_LEAD_ROLE("")

# Dashboard pages the notification buttons open.
TASK_REVIEW_URL = "/dashboard/management/tasks/task-verification"
IG_TASKS_URL = "/dashboard/ig-tasks"

# Where a task came from, as returned in the review queue's `source`.
TASK_SOURCES = ("ig_lead", "mentor", "company", "event", "admin")


def get_user_ig_lead_codes(user_id: str) -> list[str]:
    """Return active, verified IG codes for which `user_id` holds `{code} IGLead`."""
    titles = UserRoleLink.objects.filter(
        user_id=user_id,
        is_active=True,
        verified=True,
        revoked_at__isnull=True,
        role__title__endswith=_IG_LEAD_SUFFIX,
    ).values_list("role__title", flat=True)
    return sorted({title[: -len(_IG_LEAD_SUFFIX)] for title in titles if title.endswith(_IG_LEAD_SUFFIX)})


def is_ig_lead_for_ig(user_id: str, ig: InterestGroup) -> bool:
    """True if `user_id` holds an active, verified `{ig.code} IGLead` role."""
    if not ig:
        return False
    return UserRoleLink.objects.filter(
        user_id=user_id,
        is_active=True,
        verified=True,
        revoked_at__isnull=True,
        role__title=RoleType.IG_LEAD_ROLE(ig.code),
    ).exists()


def has_any_ig_lead_role(user_id: str, jwt_roles=None) -> bool:
    """True if user holds any `{code} IGLead` role in DB (or JWT fallback for read-only dropdowns)."""
    if get_user_ig_lead_codes(user_id):
        return True
    if jwt_roles:
        return (
            RoleType.IG_LEAD.value in jwt_roles
            or any(role.endswith(_IG_LEAD_SUFFIX) for role in jwt_roles)
        )
    return False


def get_user_cluster_lead_categories(user_id: str) -> list[str]:
    """Return lowercase IG cluster categories for which `user_id` holds `{cluster} ClusterIGLead`."""
    titles = UserRoleLink.objects.filter(
        user_id=user_id,
        is_active=True,
        verified=True,
        revoked_at__isnull=True,
        role__title__iendswith=_CLUSTER_LEAD_SUFFIX,
    ).values_list("role__title", flat=True)
    suffix_len = len(_CLUSTER_LEAD_SUFFIX)
    return sorted({
        title[:-suffix_len].strip().lower()
        for title in titles
        if len(title) > suffix_len and title.lower().endswith(_CLUSTER_LEAD_SUFFIX.lower())
    })


def cluster_category_q(categories: list[str], field: str = "category") -> Q:
    """Match any of `categories` on `field`, ignoring case. `categories` must not be empty."""
    query = Q()
    for category in categories:
        query |= Q(**{f"{field}__iexact": category})
    return query


def has_ig_task_access(user_id: str) -> bool:
    """True if `user_id` leads at least one IG or IG cluster."""
    return bool(get_user_ig_lead_codes(user_id) or get_user_cluster_lead_categories(user_id))


def get_manageable_igs(user_id: str):
    """Active IGs whose tasks `user_id` manages: IGs they lead, plus every IG in clusters they lead."""
    query = Q()
    if codes := get_user_ig_lead_codes(user_id):
        query |= Q(code__in=codes)
    if categories := get_user_cluster_lead_categories(user_id):
        query |= cluster_category_q(categories)
    if not query:
        return InterestGroup.objects.none()
    return InterestGroup.objects.filter(query, status=InterestGroupStatus.ACTIVE.value)


def is_cluster_lead_for_ig(user_id: str, ig: InterestGroup) -> bool:
    """True if `user_id` leads the cluster `ig` belongs to."""
    category = (ig.category or "").strip().lower() if ig else ""
    return bool(category) and category in get_user_cluster_lead_categories(user_id)


def can_manage_ig_tasks(user_id: str, ig: InterestGroup) -> bool:
    """True if `user_id` may create and edit tasks for `ig` (its IG Lead or its Cluster IG Lead)."""
    return is_ig_lead_for_ig(user_id, ig) or is_cluster_lead_for_ig(user_id, ig)


def is_admin_user(user_id: str, jwt_roles=None) -> bool:
    """True if user is an active Admin in JWT roles or UserRoleLink."""
    if jwt_roles and RoleType.ADMIN.value in jwt_roles:
        return True
    return UserRoleLink.objects.filter(
        user_id=user_id,
        is_active=True,
        verified=True,
        revoked_at__isnull=True,
        role__title=RoleType.ADMIN.value,
    ).exists()


def ig_lead_submission_exists() -> Exists:
    """Exists subquery matching tasks logged with submission_source='ig_lead'."""
    return Exists(
        SystemActionLog.objects.filter(
            entity_name="task_list",
            entity_id=OuterRef("id"),
            action_type__in=[
                SystemActionLog.ActionType.TASK_CREATE.value,
                SystemActionLog.ActionType.TASK_UPDATE.value,
                SystemActionLog.ActionType.TASK_RESUBMIT.value,
            ],
            new_data__submission_source="ig_lead",
        )
    )


def ig_lead_task_filter_q() -> Q:
    """
    Match tasks created through the IG Lead submission flow (audited with
    submission_source='ig_lead'), excluding Company, Mentor, Event, and Platform tasks.
    """
    return ig_lead_submission_exists() & Q(
        ig__isnull=False,
        submitted_by_company__isnull=True,
        event_fk__isnull=True,
    )


def is_ig_lead_submitted_task(task: TaskList) -> bool:
    """Return True only when `task` belongs to the IG Lead submission flow."""
    if (
        not task
        or task.ig_id is None
        or task.submitted_by_company_id is not None
        or task.event_fk_id is not None
    ):
        return False
    return TaskList.objects.filter(id=task.id).filter(ig_lead_task_filter_q()).exists()


def ever_approved_exists() -> Exists:
    """Exists subquery matching tasks that were approved at some point, from the audit history."""
    return Exists(
        SystemActionLog.objects.filter(
            Q(new_data__approval_status="approved") | Q(old_data__approval_status="approved"),
            entity_name="task_list",
            entity_id=OuterRef("id"),
        )
    )


def requires_admin_review(task: TaskList) -> bool:
    """
    True when `task` was approved before and has been edited since. Only an Admin
    may review it: once it is pending again it otherwise looks like a new task,
    which a Cluster IG Lead could approve. Stays true through later edits and
    rejections until an Admin approves the task.
    """
    if task.approval_status == "approved":
        return False
    ever_approved = getattr(task, "ever_approved", None)
    if ever_approved is None:
        ever_approved = TaskList.objects.filter(id=task.id).filter(ever_approved_exists()).exists()
    return bool(ever_approved)


def submitting_editor_ids(task: TaskList) -> set[str]:
    """
    Everyone whose changes are in the version of `task` waiting for review: its
    creator, its current submitter, and each lead who edited it since it was last
    approved. None of them may review it. `requested_by` alone is not enough,
    because the next lead to save the task replaces it.
    """
    logs = SystemActionLog.objects.filter(entity_name="task_list", entity_id=str(task.id))
    edits = logs.filter(
        action_type__in=[
            SystemActionLog.ActionType.TASK_CREATE.value,
            SystemActionLog.ActionType.TASK_UPDATE.value,
            SystemActionLog.ActionType.TASK_RESUBMIT.value,
        ],
        new_data__submission_source="ig_lead",
    )
    last_approved_at = (
        logs.filter(
            action_type=SystemActionLog.ActionType.TASK_REVIEW.value,
            new_data__approval_status="approved",
        )
        .order_by("-created_at")
        .values_list("created_at", flat=True)
        .first()
    )
    if last_approved_at:
        edits = edits.filter(created_at__gte=last_approved_at)
    editor_ids = {*edits.values_list("actor_user_id", flat=True), task.created_by_id, task.requested_by_id}
    return {str(user_id) for user_id in editor_ids if user_id}


def task_source_expression() -> Case:
    """
    Where a task came from, decided by how it was submitted and not by the
    submitter's roles, because one person can hold several. One of TASK_SOURCES.
    """
    platform_created = Exists(
        SystemActionLog.objects.filter(
            entity_name="task_list",
            entity_id=OuterRef("id"),
            action_type=SystemActionLog.ActionType.TASK_CREATE.value,
            new_data__submission_source="platform",
        )
    )
    return Case(
        When(submitted_by_company__isnull=False, then=Value("company")),
        When(platform_created, then=Value("admin")),
        When(event_fk__isnull=False, then=Value("event")),
        When(ig_lead_submission_exists(), then=Value("ig_lead")),
        When(requested_by__isnull=True, then=Value("admin")),
        # A company task whose company row was deleted. Mentor tasks always have an IG.
        When(ig__isnull=True, requested_by__company_profile__isnull=False, then=Value("company")),
        default=Value("mentor"),
        output_field=CharField(),
    )


def has_submitter(task: TaskList) -> bool:
    """
    False for tasks staff created themselves. Event tasks count: they save only
    their creator. A staff task linked to an event is still a staff task.
    """
    if task.requested_by_id:
        return True
    return bool(task.event_fk_id) and (
        TaskList.objects.filter(id=task.id)
        .annotate(submission_source=task_source_expression())
        .filter(submission_source="event")
        .exists()
    )


def build_task_snapshot(task: TaskList, submission_source: str = None) -> dict:
    """Build a JSON-serializable state snapshot of a TaskList row for audit history."""
    cache = getattr(task, "_prefetched_objects_cache", {})
    if "skill_links" in cache:
        skill_ids = sorted(str(link.skill_id) for link in task.skill_links.all() if link.skill_id)
    else:
        skill_ids = sorted(
            str(sid) for sid in TaskSkillLink.objects.filter(task_id=task.id).values_list("skill_id", flat=True)
        )

    snapshot = {
        "id": str(task.id),
        "title": task.title,
        "hashtag": task.hashtag,
        "description": task.description,
        "karma": task.karma,
        "ig_id": str(task.ig_id) if task.ig_id else None,
        "ig_name": task.ig.name if task.ig_id and task.ig else None,
        "ig_category": task.ig.category if task.ig_id and task.ig else None,
        "type_id": str(task.type_id) if task.type_id else None,
        "level_id": str(task.level_id) if task.level_id else None,
        "channel_id": str(task.channel_id) if task.channel_id else None,
        "discord_link": task.discord_link,
        "skill_ids": skill_ids,
        "active": bool(task.active),
        "approval_status": task.approval_status,
        "rejection_reason": task.rejection_reason,
        "usage_count": task.usage_count,
        "variable_karma": bool(task.variable_karma),
        "bonus_karma": task.bonus_karma,
        "bonus_time": task.bonus_time.isoformat() if task.bonus_time else None,
        "is_deleted": bool(task.is_deleted),
        "requested_by_id": str(task.requested_by_id) if task.requested_by_id else None,
        "reviewed_by_admin_id": str(task.reviewed_by_admin_id) if task.reviewed_by_admin_id else None,
    }
    if submission_source:
        snapshot["submission_source"] = submission_source
    return snapshot


def log_task_action(
    action_type: str,
    task: TaskList,
    actor_user: User,
    subject_user: User = None,
    old_data: dict = None,
    new_data: dict = None,
    remarks: str = None,
):
    """Persist an audit log entry in SystemActionLog for a TaskList lifecycle event."""
    return SystemActionLog.objects.create(
        action_type=action_type,
        actor_user=actor_user,
        subject_user=subject_user or task.requested_by,
        ig=task.ig,
        entity_name="task_list",
        entity_id=str(task.id),
        old_data=old_data,
        new_data=new_data,
        remarks=remarks[:500] if remarks else None,
    )


def _users_with_role(**role_filter) -> list[User]:
    return [
        link.user
        for link in UserRoleLink.objects.filter(
            is_active=True,
            verified=True,
            revoked_at__isnull=True,
            **role_filter,
        ).select_related("user")
        if link.user_id
    ]


def notify_cluster_leads_for_task(
    task: TaskList,
    actor_user: User,
    is_resubmission: bool = False,
    admin_review: bool = False,
):
    """
    Notify the people who can review `task`: the active Cluster IG Leads of
    `task.ig.category`, or Admins if that cluster has no other lead. With
    `admin_review` (an approved task was edited) only Admins are notified,
    because only they can review it.
    """
    if not task.ig or not actor_user:
        return

    cluster = (task.ig.category or "").strip().lower()
    try:
        # Nobody who cannot review the task, so Admins are told when that leaves no lead.
        excluded_ids = {str(actor_user.id)} | submitting_editor_ids(task)
        recipients = []
        if not admin_review:
            recipients = [
                user
                for user in _users_with_role(role__title__iexact=RoleType.IG_CLUSTER_LEAD_ROLE(cluster))
                if str(user.id) not in excluded_ids
            ]
        if not recipients:
            recipients = [
                user
                for user in _users_with_role(role__title=RoleType.ADMIN.value)
                if str(user.id) not in excluded_ids
            ]
    except Exception:
        logger.exception("Failed to resolve reviewer recipients for task %s", task.id)
        return

    if is_resubmission:
        title, action_label = "IG Task Resubmitted", "resubmitted"
    elif admin_review:
        title, action_label = "Approved IG Task Edited", "edited the approved task"
    else:
        title, action_label = "New IG Task Pending", "submitted"
    description = (
        f"{actor_user.full_name} {action_label} '{task.title}' "
        f"({task.ig.name}) for verification."
    )[:200]

    seen_ids = set()
    for recipient in recipients:
        if recipient.id in seen_ids:
            continue
        seen_ids.add(recipient.id)
        try:
            NotificationUtils.insert_notification(
                user=recipient,
                title=title,
                description=description,
                button="Review",
                url=TASK_REVIEW_URL,
                created_by=actor_user,
            )
        except Exception:
            logger.exception("Failed to notify reviewer %s for task %s", recipient.id, task.id)


def notify_task_submitter(
    task: TaskList,
    actor_user: User,
    title: str,
    description: str,
    button: str = "View",
    url: str = None,
):
    """
    Notify the task's creator and its last submitter of a review decision or
    deletion. They differ when another lead edited the task, and event tasks
    only have a creator.
    """
    if not actor_user:
        return

    recipients = {
        str(user.id): user
        for user in (task.requested_by, task.created_by)
        if user and str(user.id) != str(actor_user.id)
    }
    for user_id, user in recipients.items():
        try:
            NotificationUtils.insert_notification(
                user=user,
                title=title[:50],
                description=description[:200],
                button=button[:10] if button else None,
                url=url[:100] if url else None,
                created_by=actor_user,
            )
        except Exception:
            logger.exception("Failed to notify submitter %s for task %s", user_id, task.id)
