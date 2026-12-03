"""Small route checks with a fake URI; no Atlas connection or test writes."""
import io
import os
import unittest
from unittest.mock import patch
from bson import ObjectId

os.environ["MONGODB_URI"] = "mongodb://unit-test.invalid:27017"
os.environ["SECRET_KEY"] = "unit-test-secret"

from api import db as store
from api.index import app


class ForumTest(unittest.TestCase):
    def setUp(self):
        app.config["TESTING"] = True
        self.client = app.test_client()
        self.user_id = ObjectId()
        self.space_id = ObjectId()
        self.post_id = ObjectId()
        self.user = {"_id": self.user_id, "username": "hs00001", "fullName": "Học sinh",
                     "role": "STUDENT", "class": "10A1"}
        self.space = {"_id": self.space_id, "targetClass": "10A1",
                      "teacherId": ObjectId(), "subject": "Toán"}
        self.post = {"_id": self.post_id, "spaceId": self.space_id, "spaceType": "SUBJECT_CLASS",
                     "title": "Câu hỏi của lớp", "content": "Nội dung",
                     "correctCommentCount": 1, "commentCount": 2,
                     "author": {"userId": self.user_id, "fullName": "Học sinh", "role": "STUDENT"}}
        self.user_patch = patch.object(store, "get_user", return_value=self.user)
        self.get_user_mock = self.user_patch.start()
        self.addCleanup(self.user_patch.stop)

    def login_as(self, user=None):
        if user is not None:
            self.user = user
            self.get_user_mock.return_value = user
        with self.client.session_transaction() as current:
            current["user_id"] = str(self.user["_id"])
            current["_csrf"] = "test-token"

    def test_login_form_and_csrf(self):
        response = self.client.get("/login")
        self.assertEqual(response.status_code, 200)
        self.assertIn(b'name="_csrf"', response.data)
        with patch.object(store, "authenticate") as authenticate:
            response = self.client.post("/login", data={"username": "hs00001", "password": "123456"})
            self.assertEqual(response.status_code, 400)
            authenticate.assert_not_called()

    def test_login_creates_session(self):
        with self.client.session_transaction() as current:
            current["_csrf"] = "test-token"
        with patch.object(store, "authenticate", return_value=self.user):
            response = self.client.post("/login", data={
                "_csrf": "test-token", "username": "hs00001", "password": "123456"})
        self.assertEqual(response.status_code, 302)
        with self.client.session_transaction() as current:
            self.assertEqual(current["user_id"], str(self.user_id))

    def test_login_with_wrong_credentials_does_not_create_session(self):
        self.client.get("/login")
        with self.client.session_transaction() as current:
            token = current["_csrf"]
        with patch.object(store, "authenticate", side_effect=store.PermissionDenied("Sai mật khẩu")):
            response = self.client.post("/login", data={
                "_csrf": token, "username": "hs00001", "password": "wrong"})
        self.assertEqual(response.status_code, 403)
        with self.client.session_transaction() as current:
            self.assertNotIn("user_id", current)

    def test_logout_clears_session(self):
        self.login_as()
        response = self.client.post("/logout", data={"_csrf": "test-token"})
        self.assertEqual((response.status_code, response.location), (302, "/login"))
        with self.client.session_transaction() as current:
            self.assertNotIn("user_id", current)
            self.assertNotIn("_csrf", current)

    def test_password_form_and_mismatched_confirmation(self):
        self.login_as()
        response = self.client.get("/password")
        self.assertEqual(response.status_code, 200)
        self.assertIn(b'name="confirm_password"', response.data)
        with patch.object(store, "change_password") as change:
            response = self.client.post("/password", data={
                "_csrf": "test-token", "old_password": "oldpass",
                "new_password": "newpass1", "confirm_password": "newpass2"})
        self.assertEqual(response.status_code, 400)
        change.assert_not_called()

    def test_password_change_clears_session_only_on_success(self):
        data = {"_csrf": "test-token", "old_password": "oldpass",
                "new_password": "newpass1", "confirm_password": "newpass1"}
        self.login_as()
        with patch.object(store, "change_password", side_effect=store.PermissionDenied("Sai mật khẩu")):
            response = self.client.post("/password", data=data)
        self.assertEqual(response.status_code, 403)
        with self.client.session_transaction() as current:
            self.assertEqual(current["user_id"], str(self.user_id))
        with patch.object(store, "change_password") as change:
            response = self.client.post("/password", data=data)
        self.assertEqual((response.status_code, response.location), (302, "/login"))
        change.assert_called_once_with(self.user_id, "oldpass", "newpass1")
        with self.client.session_transaction() as current:
            self.assertNotIn("user_id", current)

    def test_home_redirects_anonymous_and_renders_accessible_spaces(self):
        topic = {"_id": ObjectId(), "title": "Chủ đề kiểm thử"}
        with patch.object(store, "list_spaces", return_value=([self.space], [topic])) as list_spaces:
            response = self.client.get("/")
            self.assertEqual((response.status_code, response.location), (302, "/login"))
            list_spaces.assert_not_called()
            self.login_as()
            response = self.client.get("/")
        self.assertEqual(response.status_code, 200)
        self.assertIn(f"/space/SUBJECT_CLASS/{self.space_id}", response.text)
        self.assertIn(f"/space/TOPIC/{topic['_id']}", response.text)
        list_spaces.assert_called_once_with(self.user)

    def test_student_and_teacher_cannot_open_other_class(self):
        other = {**self.space, "targetClass": "11A1"}
        with patch.object(store, "get_space", return_value=other), \
             patch.object(store, "list_posts") as list_posts:
            for role in ("STUDENT", "TEACHER"):
                with self.subTest(role=role):
                    self.login_as({**self.user, "role": role})
                    response = self.client.get(f"/space/SUBJECT_CLASS/{self.space_id}")
                    self.assertEqual(response.status_code, 403)
        list_posts.assert_not_called()

    def test_space_list_passes_filters_and_hides_extra_pagination_row(self):
        self.login_as()
        rows = [{**self.post, "_id": ObjectId(), "title": f"Bài kiểm thử {number:02d}"}
                for number in range(store.POSTS_PER_PAGE + 1)]
        with patch.object(store, "get_space", return_value=self.space), \
             patch.object(store, "list_posts", return_value=rows) as list_posts:
            response = self.client.get(f"/space/SUBJECT_CLASS/{self.space_id}", query_string={
                "q": "  hàm số  ", "status": "resolved", "page": 2})
        self.assertEqual(response.status_code, 200)
        list_posts.assert_called_once_with(
            "SUBJECT_CLASS", str(self.space_id), "hàm số", "resolved", self.user_id, 2)
        self.assertIn(rows[-2]["title"], response.text)
        self.assertNotIn(rows[-1]["title"], response.text)
        self.assertIn("page=3", response.text)

    def test_teacher_cannot_approve_another_teachers_post(self):
        teacher = {**self.user, "role": "TEACHER", "class": None}
        self.login_as(teacher)
        with patch.object(store, "set_correct",
                          side_effect=store.PermissionDenied("Bạn không phụ trách")) as approve:
            response = self.client.post(
                f"/post/{self.post_id}/mark-correct/{ObjectId()}", data={"_csrf": "test-token"})
        self.assertEqual(response.status_code, 403)
        self.assertEqual(approve.call_args.args[3], teacher)

    def test_post_form_passes_text_to_db(self):
        self.login_as()
        with patch.object(store, "get_space", return_value=self.space), \
             patch.object(store, "create_post") as create:
            response = self.client.post(
                f"/space/SUBJECT_CLASS/{self.space_id}",
                data={"_csrf": "test-token", "title": "Câu hỏi", "content": "Nội dung"},
            )
        self.assertEqual(response.status_code, 302)
        create.assert_called_once_with("SUBJECT_CLASS", str(self.space_id), self.user,
                                       "Câu hỏi", "Nội dung")

    def test_file_upload_rejected(self):
        self.login_as()
        with patch.object(store, "get_space", return_value=self.space), \
             patch.object(store, "create_post") as create:
            response = self.client.post(
                f"/space/SUBJECT_CLASS/{self.space_id}",
                data={"_csrf": "test-token", "title": "Câu hỏi", "content": "Nội dung",
                      "image": (io.BytesIO(b"not-an-image"), "bad.png")},
                content_type="multipart/form-data",
            )
        self.assertEqual(response.status_code, 400)
        create.assert_not_called()

    def test_invalid_post_id_returns_bad_request(self):
        self.login_as()
        with patch.object(store, "database") as database:
            response = self.client.get("/post/not-an-id")
        self.assertEqual(response.status_code, 400)
        database.posts.find_one.assert_not_called()

    def test_post_detail_shows_actions_for_student_and_assigned_teacher(self):
        own_comment = {"_id": ObjectId(), "author": self.post["author"],
                       "content": "Phản hồi của mình", "isCorrect": False}
        other_comment = {"_id": ObjectId(), "author": {"userId": ObjectId()},
                         "content": "Phản hồi khác", "isCorrect": True}
        post_url = f"/post/{self.post_id}"
        with patch.object(store, "get_post", return_value=self.post), \
             patch.object(store, "get_space", return_value=self.space), \
             patch.object(store, "list_comments", return_value=[own_comment, other_comment]):
            self.login_as()
            student_view = self.client.get(post_url)
            self.login_as({**self.user, "_id": self.space["teacherId"], "role": "TEACHER"})
            teacher_view = self.client.get(post_url)
        self.assertEqual((student_view.status_code, teacher_view.status_code), (200, 200))
        self.assertIn(f"{post_url}/delete", student_view.text)
        self.assertIn(f"{post_url}/comment/{own_comment['_id']}/delete", student_view.text)
        self.assertNotIn(f"{post_url}/comment/{other_comment['_id']}/delete", student_view.text)
        self.assertNotIn(f"{post_url}/mark-correct/", student_view.text)
        self.assertIn(f"{post_url}/comment/{other_comment['_id']}/delete", teacher_view.text)
        self.assertIn(f"{post_url}/mark-correct/{own_comment['_id']}", teacher_view.text)
        self.assertIn(f"{post_url}/unmark-correct/{other_comment['_id']}", teacher_view.text)

    def test_student_cannot_read_or_reply_to_post_in_another_class(self):
        self.login_as()
        with patch.object(store, "get_post", return_value=self.post), \
             patch.object(store, "get_space", return_value={**self.space, "targetClass": "11A1"}), \
             patch.object(store, "list_comments") as list_comments, \
             patch.object(store, "create_comment") as create:
            url = f"/post/{self.post_id}"
            self.assertEqual(self.client.get(url).status_code, 403)
            self.assertEqual(self.client.post(url, data={
                "_csrf": "test-token", "content": "Lời giải"}).status_code, 403)
        list_comments.assert_not_called()
        create.assert_not_called()

    def test_reply_requires_text_and_redirects_after_success(self):
        self.login_as()
        url = f"/post/{self.post_id}"
        with patch.object(store, "get_post", return_value=self.post), \
             patch.object(store, "get_space", return_value=self.space), \
             patch.object(store, "create_comment") as create:
            for data in ({"content": "   "},
                         {"content": "Lời giải", "file": (io.BytesIO(b"file"), "note.txt")}):
                with self.subTest(fields=list(data)):
                    response = self.client.post(url, data={"_csrf": "test-token", **data})
                    self.assertEqual(response.status_code, 400)
            create.assert_not_called()
            response = self.client.post(url, data={"_csrf": "test-token", "content": " Lời giải "})
        self.assertEqual((response.status_code, response.location), (302, url))
        create.assert_called_once_with(self.post, self.user, "Lời giải")

    def test_moderation_routes_pass_expected_state_and_redirect(self):
        self.login_as({**self.user, "_id": self.space["teacherId"], "role": "TEACHER"})
        comment_id = ObjectId()
        post_url = f"/post/{self.post_id}"
        for action, state in (("mark-correct", True), ("unmark-correct", False)):
            with self.subTest(action=action), patch.object(store, "set_correct") as update:
                response = self.client.post(f"{post_url}/{action}/{comment_id}",
                                            data={"_csrf": "test-token"})
                self.assertEqual((response.status_code, response.location), (302, post_url))
                update.assert_called_once_with(str(self.post_id), str(comment_id), state, self.user)

    def test_delete_comment_requires_csrf_and_redirects_after_success(self):
        comment_id = ObjectId()
        with patch.object(store, "delete_comment") as delete:
            response = self.client.post(f"/post/{self.post_id}/comment/{comment_id}/delete")
            self.assertEqual(response.status_code, 400)
            delete.assert_not_called()

            self.login_as()
            response = self.client.post(
                f"/post/{self.post_id}/comment/{comment_id}/delete",
                data={"_csrf": "test-token"},
            )
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response.headers["Location"].endswith(f"/post/{self.post_id}"))
        delete.assert_called_once_with(str(self.post_id), str(comment_id), self.user)

    def test_delete_post_redirects_to_its_space(self):
        self.login_as()
        deleted = {"spaceType": "SUBJECT_CLASS", "spaceId": self.space_id}
        with patch.object(store, "delete_post", return_value=deleted) as delete:
            response = self.client.post(
                f"/post/{self.post_id}/delete", data={"_csrf": "test-token"})
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response.headers["Location"].endswith(
            f"/space/SUBJECT_CLASS/{self.space_id}"))
        delete.assert_called_once_with(str(self.post_id), self.user)

    def test_admin_routes_reject_students_before_accessing_data(self):
        self.login_as()
        with patch.object(store, "list_spaces") as list_spaces, \
             patch.object(store, "create_topic") as create, \
             patch.object(store, "assign_teacher") as assign:
            self.assertEqual(self.client.get("/admin").status_code, 403)
            for url in ("/admin/topics", f"/admin/assign/SUBJECT_CLASS/{self.space_id}"):
                with self.subTest(url=url):
                    self.assertEqual(self.client.post(url, data={"_csrf": "test-token"}).status_code, 403)
        list_spaces.assert_not_called()
        create.assert_not_called()
        assign.assert_not_called()

    def test_admin_dashboard_renders_summary_and_lists_teachers(self):
        self.login_as({**self.user, "role": "ADMIN"})
        summary = {"users": 17, "teachers": 3, "students": 13, "classes": 1,
                   "topics": 0, "posts": 0, "comments": 0}
        teacher = {"_id": self.space["teacherId"], "fullName": "Giáo viên kiểm thử",
                   "subject": self.space["subject"]}
        with patch.object(store, "list_spaces", return_value=([self.space], [])), \
             patch.object(store, "admin_summary", return_value=summary), \
             patch.object(store, "database") as database:
            cursor = database.users.find.return_value
            cursor.sort.return_value = [teacher]
            response = self.client.get("/admin")
        self.assertEqual(response.status_code, 200)
        self.assertIn("Tài khoản: 17", response.text)
        self.assertIn(f"/admin/assign/SUBJECT_CLASS/{self.space_id}", response.text)
        self.assertIn(teacher["fullName"], response.text)
        database.users.find.assert_called_once_with({"role": "TEACHER"}, {"password": 0})
        cursor.sort.assert_called_once_with("username", 1)

    def test_admin_create_topic_validates_text_then_creates_topic(self):
        self.login_as({**self.user, "role": "ADMIN"})
        data = {"_csrf": "test-token", "title": " Ôn tập ",
                "teacher_id": str(self.space["teacherId"])}
        with patch.object(store, "create_topic") as create:
            response = self.client.post("/admin/topics", data=data)
            self.assertEqual(response.status_code, 400)
            create.assert_not_called()
            response = self.client.post("/admin/topics", data={**data, "description": " Mô tả "})
        self.assertEqual((response.status_code, response.location), (302, "/admin"))
        create.assert_called_once_with("Ôn tập", "Mô tả", data["teacher_id"])

    def test_admin_assign_passes_selected_teacher_and_space(self):
        self.login_as({**self.user, "role": "ADMIN"})
        teacher_id = str(ObjectId())
        with patch.object(store, "assign_teacher") as assign:
            response = self.client.post(f"/admin/assign/SUBJECT_CLASS/{self.space_id}",
                                        data={"_csrf": "test-token", "teacher_id": teacher_id})
        self.assertEqual((response.status_code, response.location), (302, "/admin"))
        assign.assert_called_once_with("SUBJECT_CLASS", str(self.space_id), teacher_id)

    def test_report_requires_teacher_and_queries_only_when_class_selected(self):
        row = {"username": "hs-report", "name": "Học sinh báo cáo", "posts": 1,
               "resolvedPosts": 0, "comments": 0, "correctComments": 0}
        with patch.object(store, "list_spaces", return_value=([self.space], [])) as list_spaces, \
             patch.object(store, "teacher_report", return_value=[row]) as report:
            self.login_as()
            self.assertEqual(self.client.get("/reports").status_code, 403)
            list_spaces.assert_not_called()
            self.login_as({**self.user, "_id": self.space["teacherId"], "role": "TEACHER"})
            self.assertEqual(self.client.get("/reports").status_code, 200)
            report.assert_not_called()
            response = self.client.get("/reports", query_string={"space": f"SUBJECT_CLASS:{self.space_id}"})
        self.assertEqual(response.status_code, 200)
        self.assertIn(row["username"], response.text)
        report.assert_called_once_with(self.user["_id"], "SUBJECT_CLASS", str(self.space_id))


if __name__ == "__main__":
    unittest.main()
