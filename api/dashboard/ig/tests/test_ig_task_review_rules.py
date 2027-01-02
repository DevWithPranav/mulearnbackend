"""Who may create, edit, activate and review IG tasks, and what the review
queue, history and notifications show for them.

Run with the SQLite environment described in test_ig_tasks.py:
    python manage.py test api.dashboard.ig.tests.test_ig_task_review_rules
"""
import io
import json
import re
import uuid
from datetime import timedelta

from openpyxl import Workbook

from api.dashboard.karma_voucher.karma_voucher_serializer import (
    VoucherLogCreateSerializer,
    VoucherLogUpdateSerializer,
)
from db.company import Company
from db.events import Event
from db.mentor import SystemActionLog
from db.notification import Notification
from db.task import InterestGroup, Level, TaskList, UserIgLink, VoucherLog
from db.user import UserMentor, UserRoleLink
from utils.tests.unmanaged_db import make_user
from utils.types import RoleType
from utils.utils import DateTimeUtils

from api.dashboard.ig.tests.test_ig_tasks import IGTaskTestBase

UUID_PATTERN = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.I)
IG_TASKS = "/api/v1/dashboard/ig/tasks/"
STAFF_TASKS = "/api/v1/dashboard/task/"
QUEUE = "/api/v1/dashboard/task/pending/"
MENTOR_TASKS = "/api/v1/dashboard/mentor/tasks/"


class IGTaskRulesBase(IGTaskTestBase):
    MODELS = IGTaskTestBase.MODELS + [VoucherLog]

    def setUp(self):
        super().setUp()
        self.fellow = make_user("fellow", {RoleType.FELLOW.value: True})
        self.second_ig = InterestGroup.objects.create(
            id=str(uuid.uuid4()),
            name="Mobile Development",
            code="MOBILE",
            category="Coder",  # clusters match whatever the case
            status="active",
            created_by=self.admin,
            updated_by=self.admin,
        )

    def as_admin(self):
        self._auth(self.admin, [RoleType.ADMIN.value])

    def as_coder_cl(self):
        self._auth(self.coder_cl, [RoleType.IG_CLUSTER_LEAD_ROLE("coder")])

    def as_lead(self, user=None):
        self._auth(user or self.webdev_lead, [RoleType.IG_LEAD_ROLE("WEBDEV"), RoleType.MENTOR.value])

    def payload(self, **changes):
        return {
            "title": "Build an API",
            "hashtag": f"#t-{uuid.uuid4().hex[:12]}",
            "karma": 100,
            "ig": str(self.webdev_ig.id),
            "type": str(self.task_type.id),
            **changes,
        }

    def create(self, **changes):
        resp = self.client.post(IG_TASKS, self.payload(**changes), format="json")
        self.assertEqual(resp.status_code, 200, resp.content)
        return resp.json()["response"]["id"]

    def edit(self, task_id, **changes):
        return self.client.patch(f"{IG_TASKS}{task_id}/", changes, format="json")

    def review(self, task_id, action="approve", **body):
        return self.client.patch(f"{STAFF_TASKS}{task_id}/review/", {"action": action, **body}, format="json")

    def approved_task(self, **changes):
        self.as_lead()
        task_id = self.create(**changes)
        self.as_coder_cl()
        self.assertEqual(self.review(task_id).status_code, 200)
        Notification.objects.all().delete()
        return task_id

    def raw_task(self, **fields):
        creator = fields.pop("created_by", self.admin)
        return TaskList.objects.create(**{
            "id": str(uuid.uuid4()),
            "hashtag": f"#raw-{uuid.uuid4().hex[:12]}",
            "title": "Raw task",
            "karma": 50,
            "type": self.task_type,
            "active": False,
            "approval_status": "pending",
            "created_by": creator,
            "updated_by": creator,
            **fields,
        })

    def make_event(self):
        now = DateTimeUtils.get_current_utc_time()
        return Event.objects.create(
            id=str(uuid.uuid4()),
            title="Hackathon",
            slug=uuid.uuid4().hex,
            description="Hackathon",
            scope=Event.Scope.GLOBAL,
            status=Event.Status.PUBLISHED,
            start_datetime=now,
            end_datetime=now + timedelta(days=1),
            created_by=self.admin,
            updated_by=self.admin,
        )

    def titles_for(self, user):
        return sorted(Notification.objects.filter(user=user).values_list("title", flat=True))


class ClusterLeadTests(IGTaskRulesBase):
    def test_cluster_lead_manages_every_ig_in_their_cluster_only(self):
        self.as_coder_cl()
        igs = self.client.get("/api/v1/dashboard/ig/?scope=lead").json()["response"]["data"]
        self.assertEqual({ig["code"] for ig in igs}, {"WEBDEV", "MOBILE"})

        webdev_id, mobile_id = self.create(), self.create(ig=str(self.second_ig.id))
        listed = self.client.get(IG_TASKS).json()["response"]["data"]
        self.assertEqual({t["id"] for t in listed}, {webdev_id, mobile_id})
        self.assertEqual(self.client.get(f"{IG_TASKS}{mobile_id}/").status_code, 200)
        self.assertEqual(self.client.get(f"{IG_TASKS}{mobile_id}/history/").status_code, 200)
        self.assertEqual(self.edit(mobile_id, karma=150).status_code, 200)
        self.assertEqual(self.client.delete(f"{IG_TASKS}{mobile_id}/").status_code, 200)

        # Another cluster: cannot create there, move a task there, or touch its tasks.
        other = self.client.post(IG_TASKS, self.payload(ig=str(self.crd_ig.id)), format="json")
        self.assertEqual(other.status_code, 403)
        self.assertEqual(self.edit(webdev_id, ig=str(self.crd_ig.id)).status_code, 403)
        self.assertEqual(self.client.get(f"{IG_TASKS}?ig_id={self.crd_ig.id}").status_code, 403)
        self._auth(self.creative_cl, [RoleType.IG_CLUSTER_LEAD_ROLE("creative")])
        self.assertEqual(self.client.get(f"{IG_TASKS}{webdev_id}/").status_code, 403)
        self.assertEqual(self.edit(webdev_id, karma=1).status_code, 403)
        self.assertEqual(self.client.delete(f"{IG_TASKS}{webdev_id}/").status_code, 403)

    def test_inactive_ig_and_revoked_role_are_refused(self):
        maker_cl = make_user("maker-cl", {RoleType.IG_CLUSTER_LEAD_ROLE("maker"): True})
        self._auth(maker_cl, [RoleType.IG_CLUSTER_LEAD_ROLE("maker")])
        scope = self.client.get("/api/v1/dashboard/ig/?scope=lead")
        self.assertEqual((scope.status_code, scope.json()["response"]["data"]), (200, []))
        resp = self.client.post(IG_TASKS, self.payload(ig=str(self.inactive_ig.id)), format="json")
        self.assertEqual(resp.status_code, 400)

        UserRoleLink.objects.filter(user=self.coder_cl).update(is_active=False)
        self.as_coder_cl()
        self.assertEqual(self.client.get(IG_TASKS).status_code, 403)
        self.assertEqual(self.client.post(IG_TASKS, self.payload(), format="json").status_code, 403)

    def test_own_task_is_reviewed_by_someone_else(self):
        other_cl = make_user("coder-cl-2", {RoleType.IG_CLUSTER_LEAD_ROLE("coder"): True})
        self.as_coder_cl()
        first, second = self.create(), self.create()
        self.assertEqual(self.review(first).status_code, 403)
        self.assertEqual(self.titles_for(other_cl), ["New IG Task Pending"] * 2)
        self.assertEqual(self.titles_for(self.coder_cl), [])

        self._auth(other_cl, [RoleType.IG_CLUSTER_LEAD_ROLE("coder")])
        self.assertEqual(self.review(first).status_code, 200)
        self.as_admin()
        self.assertEqual(self.review(second).status_code, 200)


    def test_editor_cannot_review_after_someone_else_saves(self):
        other_cl = make_user("coder-cl-2", {RoleType.IG_CLUSTER_LEAD_ROLE("coder"): True})
        for reviewer, role in (
            (other_cl, RoleType.IG_CLUSTER_LEAD_ROLE("coder")), (self.admin, RoleType.ADMIN.value)
        ):
            self.as_lead()
            task_id = self.create()
            self.as_coder_cl()
            self.assertEqual(self.edit(task_id, karma=900).status_code, 200)
            self.as_lead()
            self.assertEqual(self.edit(task_id, title="Same karma").status_code, 200)

            self.as_coder_cl()
            for action in ("approve", "reject", "request_changes"):
                self.assertEqual(self.review(task_id, action, reason="x").status_code, 403, action)
            self._auth(reviewer, [role])
            self.assertEqual(self.review(task_id).status_code, 200)

    def test_resubmission_skips_a_lead_who_edited(self):
        self.as_lead()
        task_id = self.create()
        self.as_coder_cl()
        self.assertEqual(self.edit(task_id, karma=900).status_code, 200)
        self.as_admin()
        self.assertEqual(self.review(task_id, "reject", reason="No").status_code, 200)
        Notification.objects.all().delete()
        self.as_lead()
        self.assertEqual(self.edit(task_id, karma=90).status_code, 200)
        self.assertEqual(self.titles_for(self.coder_cl), [])
        self.assertEqual(self.titles_for(self.admin), ["IG Task Resubmitted"])

    def test_edits_in_an_approved_version_do_not_count_later(self):
        admin_lead = make_user(
            "admin-lead", {RoleType.ADMIN.value: True, RoleType.IG_LEAD_ROLE("WEBDEV"): True}
        )
        self.as_lead()
        task_id = self.create()
        self.as_lead(admin_lead)
        self.assertEqual(self.edit(task_id, karma=70).status_code, 200)
        self.as_coder_cl()
        self.assertEqual(self.review(task_id).status_code, 200)
        self.as_lead()
        self.assertEqual(self.edit(task_id, karma=80).status_code, 200)
        self._auth(admin_lead, [RoleType.ADMIN.value])
        self.assertEqual(self.review(task_id).status_code, 200)

    def test_cluster_lead_loses_access_when_the_ig_is_deactivated(self):
        self.as_lead()
        task_id = self.create()
        InterestGroup.objects.filter(id=self.webdev_ig.id).update(status="inactive")
        url = f"{IG_TASKS}{task_id}/"
        self.as_coder_cl()
        self.assertEqual(self.client.get(url).status_code, 403)
        self.assertEqual(self.edit(task_id, karma=1).status_code, 403)
        self.assertEqual(self.client.delete(url).status_code, 403)
        self.assertEqual(self.client.get(f"{url}history/").status_code, 200)
        self.assertFalse(TaskList.objects.get(id=task_id).is_deleted)
        # The IG's own lead keeps the access they had.
        self.as_lead()
        self.assertEqual(self.client.get(url).status_code, 200)
        self.assertEqual(self.client.delete(url).status_code, 200)


class EditApprovedTaskTests(IGTaskRulesBase):
    def test_edit_takes_task_offline_until_an_admin_approves(self):
        task_id = self.approved_task()
        self.as_lead()
        resp = self.edit(task_id, karma=200)
        self.assertEqual(resp.status_code, 200)
        body = resp.json()["response"]
        self.assertEqual(
            (body["approval_status"], body["active"], body["requires_admin_review"]), ("pending", False, True)
        )
        self.assertEqual(self.titles_for(self.admin), ["Approved IG Task Edited"])
        self.assertEqual(self.titles_for(self.coder_cl), [])

        entry = self.client.get(f"{IG_TASKS}{task_id}/history/").json()["response"]["data"][0]
        self.assertEqual((entry["old_data"]["karma"], entry["new_data"]["karma"]), (100, 200))
        self.assertEqual((entry["old_data"]["status"], entry["new_data"]["status"]), ("Approved", "Pending"))

        # The cluster lead sees it, marked, but cannot decide on it.
        self.as_coder_cl()
        queued = self.client.get(QUEUE).json()["response"]["tasks"]
        self.assertEqual([(t["id"], t["requires_admin_review"]) for t in queued], [(task_id, True)])
        for action in ("approve", "reject", "request_changes"):
            self.assertEqual(self.review(task_id, action, reason="x").status_code, 403, action)

        # The mark survives a rejection and another edit.
        self.as_admin()
        self.assertEqual(self.review(task_id, "reject", reason="Too much karma").status_code, 200)
        Notification.objects.all().delete()
        self.as_lead()
        self.assertEqual(self.edit(task_id, karma=150).status_code, 200)
        self.assertEqual(self.titles_for(self.admin), ["IG Task Resubmitted"])
        self.assertEqual(self.titles_for(self.coder_cl), [])
        self.as_coder_cl()
        self.assertEqual(self.review(task_id).status_code, 403)

        self.as_admin()
        self.assertEqual(self.review(task_id).status_code, 200)
        task = TaskList.objects.get(id=task_id)
        self.assertEqual((task.approval_status, task.active, task.karma), ("approved", True, 150))
        self.as_lead()
        self.assertFalse(self.client.get(f"{IG_TASKS}{task_id}/").json()["response"]["requires_admin_review"])

    def test_cluster_lead_can_edit_but_not_reapprove(self):
        task_id = self.approved_task()
        self.as_coder_cl()
        self.assertEqual(self.edit(task_id, title="New title").status_code, 200)
        self.assertEqual(self.review(task_id).status_code, 403)
        # Nor after the IG lead edits it again, when they are no longer its submitter.
        self.as_lead()
        self.assertEqual(self.edit(task_id, title="Newer title").status_code, 200)
        self.as_coder_cl()
        self.assertEqual(self.review(task_id).status_code, 403)

    def test_saving_without_changes_keeps_the_task_live(self):
        task_id = self.approved_task(
            description="Do it", level=str(self.level.id), skill_ids=[str(self.skill_drf.id)]
        )
        task = TaskList.objects.get(id=task_id)
        self.as_lead()
        same = self.payload(
            hashtag=task.hashtag, description="Do it", level=str(self.level.id),
            discord_link="", skill_ids=[str(self.skill_drf.id)],
        )
        self.assertEqual(self.client.put(f"{IG_TASKS}{task_id}/", same, format="json").status_code, 200)
        task.refresh_from_db()
        self.assertEqual((task.approval_status, task.active), ("approved", True))

        # A change to the skills alone does count.
        self.assertEqual(self.edit(task_id, skill_ids=[]).status_code, 200)
        task.refresh_from_db()
        self.assertEqual((task.approval_status, task.active), ("pending", False))

    def test_editing_first_does_not_make_an_approved_task_deletable(self):
        task_id = self.approved_task()
        self.as_lead()
        self.assertEqual(self.client.delete(f"{IG_TASKS}{task_id}/").status_code, 400)
        self.assertEqual(self.edit(task_id, karma=5).status_code, 200)
        self.assertEqual(self.client.delete(f"{IG_TASKS}{task_id}/").status_code, 400)
        self.assertFalse(TaskList.objects.get(id=task_id).is_deleted)


class StaffActivationTests(IGTaskRulesBase):
    def test_no_unapproved_task_can_be_activated(self):
        self.as_lead()
        ig_task = TaskList.objects.get(id=self.create())
        tasks = {
            "ig lead": ig_task,
            "mentor": self.raw_task(ig=self.webdev_ig, requested_by=self.mentor_only),
            "event": self.raw_task(event_fk=self.make_event()),
            "rejected": self.raw_task(approval_status="rejected"),
            "changes requested": self.raw_task(approval_status="changes_requested"),
        }
        self._auth(self.fellow, [RoleType.FELLOW.value])
        # Clearing the IG used to hide that this is an IG lead task.
        self.assertEqual(
            self.client.put(f"{STAFF_TASKS}{ig_task.id}/", {"ig": None}, format="json").status_code, 200
        )
        for label, task in tasks.items():
            resp = self.client.put(f"{STAFF_TASKS}{task.id}/", {"active": True}, format="json")
            self.assertEqual(resp.status_code, 400, label)
            task.refresh_from_db()
            self.assertFalse(task.active, label)
            # Other edits still work.
            resp = self.client.put(f"{STAFF_TASKS}{task.id}/", {"title": "Fixed typo"}, format="json")
            self.assertEqual(resp.status_code, 200, label)

    def test_approved_task_can_be_switched_off_and_on(self):
        task = self.raw_task(approval_status="approved", active=True)
        self._auth(self.fellow, [RoleType.FELLOW.value])
        for active in (False, True):
            resp = self.client.put(f"{STAFF_TASKS}{task.id}/", {"active": active}, format="json")
            self.assertEqual(resp.status_code, 200)
            task.refresh_from_db()
            self.assertEqual(task.active, active)

    def test_refused_event_task_returns_to_the_queue_when_edited(self):
        event = self.make_event()
        refused = self.raw_task(event_fk=event, approval_status="rejected", rejection_reason="No")
        approved = self.raw_task(event_fk=event, approval_status="approved", active=True)
        self.as_admin()
        for task, expected in ((refused, ("pending", False, None)), (approved, ("approved", True, None))):
            resp = self.client.patch(
                f"/api/v1/dashboard/events/manage/{event.id}/tasks/{task.id}/", {"title": "Better"}, format="json"
            )
            self.assertEqual(resp.status_code, 200, resp.content)
            task.refresh_from_db()
            self.assertEqual((task.approval_status, task.active, task.rejection_reason), expected)


class VoucherTests(IGTaskRulesBase):
    def setUp(self):
        super().setUp()
        self.approved = self.raw_task(approval_status="approved", active=True)
        self.bad = {
            "pending": self.raw_task(),
            "rejected": self.raw_task(approval_status="rejected"),
            "changes requested": self.raw_task(approval_status="changes_requested"),
            "deleted": self.raw_task(approval_status="approved", is_deleted=True),
        }

    def voucher_data(self, task):
        return {
            "user": self.student.muid, "task": task.hashtag, "karma": 10,
            "month": "January", "week": "W1",
        }

    def test_create_requires_an_approved_task(self):
        for label, task in self.bad.items():
            serializer = VoucherLogCreateSerializer(data=self.voucher_data(task))
            self.assertFalse(serializer.is_valid(), label)
            self.assertIn("task", serializer.errors, label)
        serializer = VoucherLogCreateSerializer(data=self.voucher_data(self.approved))
        self.assertTrue(serializer.is_valid(), serializer.errors)
        self.assertEqual(serializer.validated_data["task"], self.approved.id)

    def test_deleted_task_does_not_block_a_live_one_with_the_same_hashtag(self):
        self.raw_task(hashtag=self.approved.hashtag, approval_status="approved", is_deleted=True)
        serializer = VoucherLogCreateSerializer(data=self.voucher_data(self.approved))
        self.assertTrue(serializer.is_valid(), serializer.errors)

    def test_update_checks_only_a_changed_task(self):
        voucher = VoucherLog.objects.create(
            id=str(uuid.uuid4()), code="V1", user=self.student, task=self.bad["pending"], karma=10,
            month="January", week="W1", claimed=False, created_by=self.admin, updated_by=self.admin,
        )
        same = VoucherLogUpdateSerializer(
            voucher, data={"hashtag": voucher.task.hashtag, "new_karma": 20}, partial=True
        )
        self.assertTrue(same.is_valid(), same.errors)
        changed = VoucherLogUpdateSerializer(voucher, data={"hashtag": self.bad["rejected"].hashtag}, partial=True)
        self.assertFalse(changed.is_valid())

    def test_bulk_import_reports_unapproved_tasks(self):
        headers = ["muid", "karma", "hashtag", "month", "week", "description", "event"]
        book = Workbook()
        book.active.append(headers)
        for task in self.bad.values():
            book.active.append([self.student.muid, 10, task.hashtag, "January", "W1", "d", "e"])
        upload = io.BytesIO()
        book.save(upload)
        upload.seek(0)
        upload.name = "vouchers.xlsx"
        self.as_admin()
        resp = self.client.post("/api/v1/dashboard/karma-voucher/import/", {"voucher_log": upload})
        failed = resp.json()["response"]["Failed"]
        self.assertEqual({row["hashtag"] for row in failed}, {t.hashtag for t in self.bad.values()})
        self.assertEqual(VoucherLog.objects.count(), 0)


class MentorApiTests(IGTaskRulesBase):
    def setUp(self):
        super().setUp()
        for user in (self.webdev_lead, self.mentor_only):
            UserIgLink.objects.create(
                id=str(uuid.uuid4()), user=user, ig=self.webdev_ig, is_active=True,
                assignment_type=UserIgLink.AssignmentType.MENTOR, created_by=self.admin,
            )
            UserMentor.objects.create(
                id=str(uuid.uuid4()), user=user, is_active=True, created_by=self.admin, updated_by=self.admin
            )

    def test_ig_lead_task_is_not_reachable(self):
        task_id = self.approved_task()
        own = self.raw_task(ig=self.webdev_ig, requested_by=self.webdev_lead, created_by=self.webdev_lead)
        self.as_lead()
        listed = self.client.get(MENTOR_TASKS).json()["response"]["data"]
        self.assertEqual([t["id"] for t in listed], [own.id])
        url = f"{MENTOR_TASKS}{task_id}/"
        before = TaskList.objects.get(id=task_id)
        for resp in (
            self.client.get(url), self.client.put(url, {"karma": 500}, format="json"), self.client.delete(url)
        ):
            self.assertEqual(resp.json()["statusCode"], 404)
        after = TaskList.objects.get(id=task_id)
        self.assertEqual((after.karma, after.approval_status, after.active), (before.karma, "approved", True))

    def test_mentor_edit_is_recorded(self):
        task = self.raw_task(ig=self.webdev_ig, requested_by=self.mentor_only, created_by=self.mentor_only)
        self._auth(self.mentor_only, [RoleType.MENTOR.value])
        resp = self.client.put(f"{MENTOR_TASKS}{task.id}/", {"karma": 70}, format="json")
        self.assertEqual(resp.status_code, 200, resp.content)
        log = SystemActionLog.objects.get(entity_id=task.id)
        self.assertEqual((log.action_type, log.old_data["karma"], log.new_data["karma"]), ("TASK_UPDATE", 50, 70))
        self.assertEqual(log.actor_user_id, self.mentor_only.id)


class NotificationTests(IGTaskRulesBase):
    def test_pending_edits_are_quiet_and_resubmissions_are_not(self):
        self.as_lead()
        task_id = self.create()
        note = Notification.objects.get(user=self.coder_cl)
        self.assertEqual(note.url, "/dashboard/management/tasks/task-verification")
        for karma in (10, 20, 30):
            self.assertEqual(self.edit(task_id, karma=karma).status_code, 200)
        self.assertEqual(self.titles_for(self.coder_cl), ["New IG Task Pending"])

        for action in ("reject", "request_changes"):
            self.as_coder_cl()
            self.assertEqual(self.review(task_id, action, reason="Fix it").status_code, 200)
            Notification.objects.all().delete()
            self.as_lead()
            self.assertEqual(self.edit(task_id, karma=40).status_code, 200)
            self.assertEqual(self.titles_for(self.coder_cl), ["IG Task Resubmitted"], action)

    def test_new_reviewers_hear_about_a_pending_task(self):
        # Moved to another cluster: its lead has never heard of the task.
        both = make_user(
            "two-igs", {RoleType.IG_LEAD_ROLE("WEBDEV"): True, RoleType.IG_LEAD_ROLE("CRD"): True}
        )
        self.as_lead(both)
        task_id = self.create()
        self.assertEqual(self.edit(task_id, ig=str(self.crd_ig.id)).status_code, 200)
        self.assertEqual(self.titles_for(self.creative_cl), ["New IG Task Pending"])

        # Edited by the only cluster lead, who can then no longer review it: admins take over.
        self.as_lead()
        second = self.create()
        self.assertEqual(self.titles_for(self.admin), [])
        self.as_coder_cl()
        self.assertEqual(self.edit(second, karma=5).status_code, 200)
        self.assertEqual(self.review(second).status_code, 403)
        self.assertEqual(self.titles_for(self.admin), ["New IG Task Pending"])

    def test_decision_reaches_creator_and_last_submitter(self):
        self.as_lead()
        task_id = self.create()
        self.as_lead(self.webdev_colead)
        self.assertEqual(self.edit(task_id, karma=60).status_code, 200)
        self.as_coder_cl()
        self.assertEqual(self.review(task_id).status_code, 200)
        for user in (self.webdev_lead, self.webdev_colead):
            note = Notification.objects.get(user=user)
            self.assertEqual((note.title, note.url), ("Task Approved", "/dashboard/ig-tasks"))

        event_task = self.raw_task(event_fk=self.make_event(), created_by=self.student)
        self.as_admin()
        self.assertEqual(self.review(event_task.id).status_code, 200)
        self.assertEqual(self.titles_for(self.student), ["Task Approved"])


class HistoryTests(IGTaskRulesBase):
    def history(self, task_id):
        return self.client.get(f"{IG_TASKS}{task_id}/history/").json()["response"]["data"]

    def test_history_shows_names_and_no_ids(self):
        self.as_lead()
        task_id = self.create(
            level=str(self.level.id), channel=str(self.channel.id),
            skill_ids=[str(self.skill_drf.id), str(self.skill_django.id)],
        )
        self.as_coder_cl()
        self.assertEqual(self.review(task_id).status_code, 200)
        reviewed, created = self.history(task_id)
        for entry in (reviewed, created):
            self.assertIsNone(UUID_PATTERN.search(json.dumps([entry["old_data"], entry["new_data"]])))
            for snapshot in (entry["old_data"] or {}, entry["new_data"]):
                self.assertFalse([key for key in snapshot if key == "id" or key.endswith(("_id", "_ids"))])

        new = created["new_data"]
        self.assertIsNone(created["old_data"])
        self.assertEqual(
            {k: new[k] for k in ("ig_name", "type", "level", "channel", "skills", "requested_by", "submitted_by", "status")},
            {
                "ig_name": "Web Development", "type": "Challenge", "level": "Level 4",
                "channel": "web-development", "skills": "Django, DRF", "requested_by": "webdev-lead",
                "submitted_by": "IG Lead", "status": "Pending",
            },
        )
        for empty in ("discord_link", "rejection_reason", "description", "reviewed_by", "bonus_time"):
            self.assertNotIn(empty, new)
        self.assertEqual(reviewed["new_data"]["reviewed_by"], "coder-cl")
        self.assertNotIn("submitted_by", reviewed["new_data"])
        # The saved row still carries what marks this as an IG lead task.
        saved = SystemActionLog.objects.get(entity_id=task_id, action_type="TASK_CREATE")
        self.assertEqual(saved.new_data["submission_source"], "ig_lead")

    def test_missing_rows_and_names(self):
        self.as_lead()
        task_id = self.create(level=str(self.level.id))
        TaskList.objects.filter(id=task_id).update(level=None)
        # Plain delete: an ORM delete() follows cascades into tables not created here.
        Level.objects.filter(id=self.level.id)._raw_delete("default")
        self.webdev_lead.full_name = ""
        self.webdev_lead.save()
        new = self.history(task_id)[0]["new_data"]
        self.assertEqual((new["level"], new["requested_by"]), ("Deleted", "webdev-lead@mulearn"))

    def test_query_count_does_not_grow_with_entries(self):
        self.as_lead()
        task_id = self.create()
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        self.history(task_id)  # fills the per-user caches
        counts = []
        for _ in range(2):
            for _ in range(3):
                self.edit(task_id, title=uuid.uuid4().hex)
            with CaptureQueriesContext(connection) as queries:
                self.history(task_id)
            counts.append(len(queries))
        self.assertEqual(counts[0], counts[1])


class ReviewQueueTests(IGTaskRulesBase):
    def setUp(self):
        super().setUp()
        company_user = make_user("acme-user", {RoleType.COMPANY.value: True, RoleType.MENTOR.value: True})
        company = Company.objects.create(
            id=str(uuid.uuid4()), company_user=company_user, name="Acme", description="d", slug="acme", status="active"
        )
        self.as_lead()  # also a mentor, so roles alone would give the wrong answer
        self.expected = {
            self.create(): "ig_lead",
            self.raw_task(ig=self.webdev_ig, requested_by=self.webdev_lead).id: "mentor",
            self.raw_task(ig=self.webdev_ig, requested_by=company_user, submitted_by_company=company).id: "company",
            self.raw_task(requested_by=company_user).id: "company",  # its company row was deleted
            self.raw_task(event_fk=self.make_event(), created_by=self.mentor_only).id: "event",
            self.raw_task().id: "admin",
        }

    def queue(self, query=""):
        resp = self.client.get(f"{QUEUE}{query}")
        self.assertEqual(resp.status_code, 200, resp.content)
        return resp.json()["response"]["tasks"]

    def test_source_is_returned_and_matches_the_filter(self):
        self.as_admin()
        self.assertEqual({t["id"]: t["source"] for t in self.queue()}, self.expected)
        for source in ("ig_lead", "mentor", "company", "event", "admin"):
            wanted = {pk for pk, value in self.expected.items() if value == source}
            self.assertEqual({t["id"] for t in self.queue(f"?source={source}")}, wanted, source)
            self.assertEqual({t["id"] for t in self.queue(f"?role={source}")}, wanted, source)

    def test_staff_task_linked_to_an_event_is_an_admin_task(self):
        event = self.make_event()
        self.as_admin()
        body = {
            "title": "Staff", "hashtag": "#staff-event", "karma": 5, "type": str(self.task_type.id),
            "event_id": event.id, "created_by": self.admin.id, "updated_by": self.admin.id,
        }
        self.assertEqual(self.client.post(STAFF_TASKS, body, format="json").status_code, 200)
        found = [t for t in self.queue("?approval_status=approved") if t["hashtag"] == "#staff-event"]
        self.assertEqual([(t["source"], t["requested_by"]) for t in found], [("admin", None)])
        by_admin = self.queue(f"?approval_status=approved&requested_by={self.admin.id}")
        self.assertEqual(by_admin, [])

        # Deleting it does not tell its staff creator that "your task" was deleted.
        other_admin = make_user("admin-2", {RoleType.ADMIN.value: True})
        self._auth(other_admin, [RoleType.ADMIN.value])
        self.assertEqual(self.client.delete(f"{STAFF_TASKS}{found[0]['id']}/").status_code, 200)
        self.assertEqual(self.titles_for(self.admin), [])

    def test_event_task_creator_hears_about_a_deletion(self):
        self.as_admin()
        (task,) = self.queue("?source=event")
        self.assertEqual(self.client.delete(f"{STAFF_TASKS}{task['id']}/").status_code, 200)
        self.assertEqual(self.titles_for(self.mentor_only), ["Task Deleted"])

    def test_event_task_shows_its_creator_as_submitter(self):
        self.as_admin()
        (task,) = self.queue("?source=event")
        self.assertEqual(task["requested_by"]["full_name"], "mentor-only")
        self.assertEqual([t["id"] for t in self.queue(f"?requested_by={self.mentor_only.id}")], [task["id"]])
        self.assertIn(task["id"], [t["id"] for t in self.queue("?search=mentor-only")])

    def test_query_count_does_not_grow_with_tasks(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        self.as_admin()
        self.queue()  # fills the per-user caches
        with CaptureQueriesContext(connection) as first:
            self.queue()
        for _ in range(4):
            self.raw_task(ig=self.webdev_ig, requested_by=self.webdev_lead)
        with CaptureQueriesContext(connection) as second:
            self.queue()
        self.assertEqual(len(first), len(second))

    def test_unknown_values_are_refused(self):
        self.as_admin()
        for query in ("?source=robot", "?role=robot", "?approval_status=maybe"):
            self.assertEqual(self.client.get(f"{QUEUE}{query}").status_code, 400, query)
        self.assertEqual(len(self.queue("?approval_status=")), len(self.expected))
        missing = self.review(uuid.uuid4())
        self.assertEqual(missing.status_code, 404)
        self.assertEqual(missing.json()["message"]["error_code"], "TASK_NOT_FOUND")


class InputRuleTests(IGTaskRulesBase):
    def test_bad_values_are_refused(self):
        self.as_lead()
        for field, value in (
            ("hashtag", "no-hash"), ("hashtag", "#two words"), ("hashtag", "#"), ("hashtag", "##"),
            ("discord_link", "javascript:alert(1)"), ("discord_link", "ftp://example.com/x"),
            ("discord_link", "https://"), ("discord_link", "http://[bad"), ("discord_link", "discord.com/x"),
            ("title", "<script>alert(1)</script>"), ("title", "<img src=x onerror=alert(1)>"),
            ("title", '<img src="x"onerror =alert(1)>'), ("title", "<svg/onload=alert(1)>"), ("karma", 100_001), ("karma", 2147483647), ("karma", 0),
        ):
            resp = self.client.post(IG_TASKS, self.payload(**{field: value}), format="json")
            self.assertEqual(resp.status_code, 400, (field, value))
            self.assertIn(field, resp.json()["message"], (field, value))

    def test_good_values_are_accepted(self):
        self.as_lead()
        for changes in (
            {"title": "Handle condition=true"}, {"hashtag": "#C#-basics"}, {"hashtag": " #trimmed "}, {"karma": 100_000}, {"discord_link": None},
            {"discord_link": ""}, {"discord_link": "https://discord.com/channels/1/2"},
            {"description": "Add a <script> tag to the page"},
        ):
            self.create(**changes)

    def test_task_with_an_old_style_hashtag_can_still_be_edited(self):
        self.as_lead()
        task_id = self.create()
        TaskList.objects.filter(id=task_id).update(hashtag="old style")
        resp = self.client.put(f"{IG_TASKS}{task_id}/", self.payload(hashtag="old style", karma=5), format="json")
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(self.edit(task_id, hashtag="still bad").status_code, 400)
