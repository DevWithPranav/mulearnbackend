import re
from urllib.parse import urlparse

from rest_framework import serializers

from db.mentor import SystemActionLog
from db.skill import Skill
from db.task import Channel, Level, TaskList, TaskType
from db.user import User
from utils.task_verification import requires_admin_review
from utils.types import InterestGroupStatus
from utils.validators import validate_safe_text

MAX_IG_TASK_KARMA = 100_000
_HASHTAG_PATTERN = re.compile(r"#[^\s#]\S*")


class IGTaskSerializer(serializers.ModelSerializer):
    """Read serializer for IG Lead tasks, matching TaskList contract + audit/review metadata."""

    channel = serializers.SerializerMethodField()
    type = serializers.SerializerMethodField()
    level = serializers.SerializerMethodField()
    org = serializers.SerializerMethodField()
    ig = serializers.SerializerMethodField()
    ig_id = serializers.CharField(read_only=True)
    reviewed_by = serializers.SerializerMethodField()
    requested_by = serializers.SerializerMethodField()
    created_by = serializers.SerializerMethodField()
    updated_by = serializers.SerializerMethodField()
    skills = serializers.SerializerMethodField()
    requires_admin_review = serializers.SerializerMethodField()

    class Meta:
        model = TaskList
        fields = [
            "id",
            "hashtag",
            "discord_link",
            "title",
            "description",
            "karma",
            "channel",
            "type",
            "active",
            "variable_karma",
            "usage_count",
            "level",
            "org",
            "ig",
            "ig_id",
            "event",
            "bonus_karma",
            "bonus_time",
            "approval_status",
            "requires_admin_review",
            "rejection_reason",
            "reviewed_by",
            "reviewed_at",
            "requested_by",
            "requested_at",
            "skills",
            "created_by",
            "created_at",
            "updated_by",
            "updated_at",
        ]

    def get_requires_admin_review(self, obj):
        return requires_admin_review(obj)

    def get_channel(self, obj):
        return obj.channel.name if obj.channel_id and obj.channel else None

    def get_type(self, obj):
        return obj.type.title if obj.type_id and obj.type else None

    def get_level(self, obj):
        return obj.level.name if obj.level_id and obj.level else None

    def get_org(self, obj):
        return obj.org.title if obj.org_id and obj.org else None

    def get_ig(self, obj):
        return obj.ig.name if obj.ig_id and obj.ig else None

    def get_reviewed_by(self, obj):
        return obj.reviewed_by_admin.full_name if obj.reviewed_by_admin_id and obj.reviewed_by_admin else None

    def get_requested_by(self, obj):
        return obj.requested_by.full_name if obj.requested_by_id and obj.requested_by else None

    def get_created_by(self, obj):
        return obj.created_by.full_name if obj.created_by_id and obj.created_by else None

    def get_updated_by(self, obj):
        return obj.updated_by.full_name if obj.updated_by_id and obj.updated_by else None

    def get_skills(self, obj):
        return [
            {"id": str(link.skill.id), "name": link.skill.name, "code": link.skill.code}
            for link in obj.skill_links.all()
            if link.skill_id and link.skill
        ]


class _BaseIGTaskWriteSerializer(serializers.ModelSerializer):
    """
    Shared validation for IG Lead task creation and updates.
    Admin-only fields (`usage_count`, `variable_karma`, `bonus_karma`, `bonus_time`)
    and workflow fields (`active`, `approval_status`, review/audit columns) are
    excluded from writable fields and enforced server-side.
    """

    karma = serializers.IntegerField(min_value=1, max_value=MAX_IG_TASK_KARMA, required=True)
    skill_ids = serializers.ListField(
        child=serializers.CharField(max_length=36),
        required=False,
        allow_empty=True,
        write_only=True,
    )

    class Meta:
        model = TaskList
        fields = (
            "hashtag",
            "discord_link",
            "title",
            "description",
            "karma",
            "channel",
            "type",
            "level",
            "ig",
            "skill_ids",
        )
        extra_kwargs = {
            "ig": {"required": True, "allow_null": False},
            "type": {"required": True, "allow_null": False},
            "title": {"required": True, "allow_blank": False},
            "hashtag": {"required": True, "allow_blank": False},
        }

    def validate_hashtag(self, value):
        cleaned = value.strip()
        if not cleaned:
            raise serializers.ValidationError("Hashtag cannot be empty.")
        # Learners already use a saved hashtag, so an old one is only checked when it changes.
        is_unchanged = self.instance and cleaned == self.instance.hashtag
        if not is_unchanged and not _HASHTAG_PATTERN.fullmatch(cleaned):
            raise serializers.ValidationError(
                "Hashtag must start with '#' and cannot contain spaces."
            )
        qs = TaskList.objects.filter(hashtag__iexact=cleaned)
        if self.instance:
            qs = qs.exclude(pk=self.instance.pk)
        existing = qs.values("is_deleted").first()
        if existing:
            if existing["is_deleted"]:
                raise serializers.ValidationError("This hashtag was used by a deleted task.")
            raise serializers.ValidationError("A task with this hashtag already exists.")
        return cleaned

    def validate_title(self, value):
        validate_safe_text(value)
        return value

    def validate_discord_link(self, value):
        value = (value or "").strip()
        if not value:
            return None
        try:
            parsed = urlparse(value)
            is_web_link = parsed.scheme in ("http", "https") and bool(parsed.hostname)
        except ValueError:
            is_web_link = False
        if not is_web_link:
            raise serializers.ValidationError("Enter a valid link starting with http:// or https://.")
        return value

    def validate_ig(self, value):
        if value.status != InterestGroupStatus.ACTIVE.value:
            raise serializers.ValidationError("Selected Interest Group is not active.")
        return value

    def validate_skill_ids(self, value):
        if not value:
            return []
        unique_ids = list(dict.fromkeys(str(sid).strip() for sid in value if str(sid).strip()))
        active_ids = set(
            Skill.objects.filter(id__in=unique_ids, is_active=True).values_list("id", flat=True)
        )
        invalid = [sid for sid in unique_ids if sid not in active_ids]
        if invalid:
            raise serializers.ValidationError(
                f"Invalid or inactive skill IDs: {', '.join(invalid)}"
            )
        return unique_ids


class IGTaskCreateSerializer(_BaseIGTaskWriteSerializer):
    """Create serializer for IG Lead tasks."""


class IGTaskUpdateSerializer(_BaseIGTaskWriteSerializer):
    """Update/resubmit serializer for IG Lead tasks (supports PUT and partial PATCH)."""

    karma = serializers.IntegerField(min_value=1, max_value=MAX_IG_TASK_KARMA, required=False)


_SOURCE_LABELS = {
    "ig_lead": "IG Lead",
    "mentor": "Mentor",
    "company": "Company",
    "event": "Event",
    "platform": "Admin",
}
_STATUS_LABELS = dict(TaskList.APPROVAL_STATUS_CHOICES)

# Snapshot fields shown as saved. This is a fixed list, so an id added to the
# snapshot later cannot reach the history screen by accident.
_PLAIN_SNAPSHOT_FIELDS = (
    "title",
    "hashtag",
    "description",
    "karma",
    "ig_name",
    "ig_category",
    "discord_link",
    "active",
    "rejection_reason",
    "usage_count",
    "variable_karma",
    "bonus_karma",
    "bonus_time",
    "is_deleted",
)
# {snapshot id field: name shown instead}
_NAMED_SNAPSHOT_FIELDS = {
    "type_id": "type",
    "level_id": "level",
    "channel_id": "channel",
    "requested_by_id": "requested_by",
    "reviewed_by_admin_id": "reviewed_by",
}
_SNAPSHOT_USER_FIELDS = ("requested_by_id", "reviewed_by_admin_id")
_DELETED_LABEL = "Deleted"


def snapshot_names(logs) -> dict[str, str]:
    """{id: name} for every id in the snapshots of `logs`, with one query per table."""
    ids = {"type_id": set(), "level_id": set(), "channel_id": set(), "skill_ids": set(), "user": set()}
    for log in logs:
        for snapshot in (log.old_data, log.new_data):
            if not isinstance(snapshot, dict):
                continue
            for field in ("type_id", "level_id", "channel_id"):
                ids[field].add(snapshot.get(field))
            ids["skill_ids"].update(snapshot.get("skill_ids") or [])
            ids["user"].update(snapshot.get(field) for field in _SNAPSHOT_USER_FIELDS)

    names = {}
    for key, model, name_field in (
        ("type_id", TaskType, "title"),
        ("level_id", Level, "name"),
        ("channel_id", Channel, "name"),
        ("skill_ids", Skill, "name"),
    ):
        if wanted := ids[key] - {None, ""}:
            names.update(
                (str(pk), name)
                for pk, name in model.objects.filter(id__in=wanted).values_list("id", name_field)
            )
    if wanted := ids["user"] - {None, ""}:
        names.update(
            (str(pk), full_name or muid)
            for pk, full_name, muid in User.every.filter(id__in=wanted).values_list("id", "full_name", "muid")
        )
    return names


class IGTaskAuditLogSerializer(serializers.ModelSerializer):
    """
    Read serializer for task audit history entries stored in SystemActionLog.

    The saved snapshots hold ids; old_data and new_data show names instead. Pass
    `names` from snapshot_names() in the context. The stored rows stay as they
    are, because submission_source in them is what marks an IG Lead task.
    """

    actor = serializers.SerializerMethodField()
    old_data = serializers.SerializerMethodField()
    new_data = serializers.SerializerMethodField()

    class Meta:
        model = SystemActionLog
        fields = [
            "id",
            "action_type",
            "actor",
            "old_data",
            "new_data",
            "remarks",
            "created_at",
        ]

    def get_old_data(self, obj):
        return self._readable(obj.old_data, is_creation=False)

    def get_new_data(self, obj):
        return self._readable(obj.new_data, is_creation=not obj.old_data)

    def _readable(self, snapshot, is_creation: bool):
        if not isinstance(snapshot, dict):
            return None
        names = self.context.get("names", {})

        def name_of(pk):
            return names.get(str(pk), _DELETED_LABEL) if pk else None

        data = {field: snapshot[field] for field in _PLAIN_SNAPSHOT_FIELDS if field in snapshot}
        for field, shown_as in _NAMED_SNAPSHOT_FIELDS.items():
            if field in snapshot:
                data[shown_as] = name_of(snapshot[field])
        if "skill_ids" in snapshot:
            skills = sorted((name_of(pk) for pk in snapshot["skill_ids"] or []), key=str.lower)
            data["skills"] = ", ".join(skills) or "None"
        if "approval_status" in snapshot:
            status = snapshot["approval_status"]
            data["status"] = _STATUS_LABELS.get(status, status)

        if is_creation:
            # Later entries would otherwise list this as a change on every edit.
            source = snapshot.get("submission_source")
            data["submitted_by"] = _SOURCE_LABELS.get(source)
            data = {key: value for key, value in data.items() if value not in (None, "")}
        return data

    def get_actor(self, obj):
        if not obj.actor_user_id or not obj.actor_user:
            return None
        return {
            "id": str(obj.actor_user_id),
            "full_name": obj.actor_user.full_name,
        }
