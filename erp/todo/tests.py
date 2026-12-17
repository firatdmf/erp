from django.contrib.auth.models import User
from django.test import TestCase
from django.utils import timezone

from authentication.models import Member
from todo.models import Task


class EditFormDeleteButtonTests(TestCase):
    """The edit panel offers Delete only to people allowed to delete."""

    def setUp(self):
        self.owner = User.objects.create_user("task_owner_test", password="pw")
        owner_member, _ = Member.objects.get_or_create(user=self.owner)
        self.stranger = User.objects.create_user("task_stranger_test", password="pw")
        Member.objects.get_or_create(user=self.stranger)
        self.task = Task.objects.create(
            name="Call the mill", due_date=timezone.now().date(),
            created_by=owner_member)

    def edit_form(self, user):
        self.client.force_login(user)
        return self.client.get(f"/todo/tasks/{self.task.id}/edit_form").content.decode()

    def test_the_creator_sees_delete(self):
        self.assertIn("deleteTaskFromEditForm(", self.edit_form(self.owner))

    def test_someone_who_cannot_delete_sees_no_delete(self):
        self.assertNotIn("deleteTaskFromEditForm(", self.edit_form(self.stranger))
