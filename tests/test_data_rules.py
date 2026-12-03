"""Focused data-rule tests; all MongoDB objects here are local fakes."""
import os
import unittest
from unittest.mock import MagicMock, call, patch

from bson import ObjectId

os.environ["MONGODB_URI"] = "mongodb://unit-test.invalid:27017"

from api import db as store
from ensure_indexes import ensure_indexes


class DataRulesTest(unittest.TestCase):
    def test_authenticate_rejects_non_string_before_database_lookup(self):
        fake_db = MagicMock()
        with patch.object(store, "database", fake_db):
            for username, password in (({"$ne": ""}, "secret"), ("admin", {"$ne": ""})):
                with self.assertRaises(store.PermissionDenied):
                    store.authenticate(username, password)
        fake_db.users.find_one.assert_not_called()

    def test_change_password_requires_correct_current_password_and_minimum_length(self):
        user = {"_id": ObjectId(), "password": "stored-hash"}
        with patch.object(store, "database") as database, \
             patch.object(store, "get_user", return_value=user) as get_user, \
             patch.object(store.bcrypt, "checkpw", return_value=False) as check_password:
            with self.assertRaises(store.InvalidInput):
                store.change_password(user["_id"], "oldpass", "short")
            get_user.assert_not_called()
            with self.assertRaises(store.PermissionDenied):
                store.change_password(user["_id"], "wrong", "newpass1")
        check_password.assert_called_once_with(b"wrong", b"stored-hash")
        database.users.update_one.assert_not_called()

    def test_change_password_hashes_new_value_and_checks_for_concurrent_change(self):
        user = {"_id": ObjectId(), "password": "stored-hash"}
        with patch.object(store, "database") as database, \
             patch.object(store, "get_user", return_value=user), \
             patch.object(store.bcrypt, "checkpw", return_value=True), \
             patch.object(store.bcrypt, "hashpw", return_value=b"new-hash") as hash_password:
            database.users.update_one.side_effect = [MagicMock(modified_count=1), MagicMock(modified_count=0)]
            store.change_password(user["_id"], "oldpass", "newpass1")
            with self.assertRaises(store.ConflictError):
                store.change_password(user["_id"], "oldpass", "newpass1")
        expected = call({"_id": user["_id"], "password": "stored-hash"}, {"$set": {"password": "new-hash"}})
        self.assertEqual(database.users.update_one.call_args_list, [expected, expected])
        self.assertEqual([invocation.args[0] for invocation in hash_password.call_args_list],
                         [b"newpass1", b"newpass1"])

    def test_create_post_is_single_atomic_insert_without_transaction(self):
        space = {"_id": ObjectId()}
        user = {"_id": ObjectId(), "fullName": "Học sinh", "role": "STUDENT"}
        inserted_id = ObjectId()
        fake_db = MagicMock()
        fake_db.posts.insert_one.return_value.inserted_id = inserted_id
        fake_client = MagicMock()
        with patch.object(store, "database", fake_db), \
             patch.object(store, "client", fake_client), \
             patch.object(store, "get_space", return_value=space):
            result = store.create_post("TOPIC", space["_id"], user, "Tiêu đề", "Nội dung")
        self.assertEqual(result, inserted_id)
        doc = fake_db.posts.insert_one.call_args.args[0]
        self.assertEqual(doc["commentCount"], 0)
        self.assertEqual(doc["correctCommentCount"], 0)
        fake_client.start_session.assert_not_called()

    def test_comment_insert_increments_parent_in_same_transaction(self):
        post = {"_id": ObjectId(), "spaceId": ObjectId(), "spaceType": "TOPIC",
                "author": {"userId": ObjectId()}}
        user = {"_id": ObjectId(), "fullName": "Học sinh", "role": "STUDENT"}
        fake_db = MagicMock()
        fake_db.posts.update_one.return_value.matched_count = 1
        fake_client = MagicMock()
        with patch.object(store, "database", fake_db), patch.object(store, "client", fake_client):
            store.create_comment(post, user, "Lời giải")
        comment = fake_db.comments.insert_one.call_args.args[0]
        self.assertNotIn("spaceId", comment)
        self.assertEqual(comment["postId"], post["_id"])
        self.assertEqual(fake_db.posts.update_one.call_args.args[1], {"$inc": {"commentCount": 1}})
        self.assertIs(
            fake_db.comments.insert_one.call_args.kwargs["session"],
            fake_db.posts.update_one.call_args.kwargs["session"],
        )
    def test_delete_comment_twice_decrements_count_only_once(self):
        post_id, comment_id, author_id = ObjectId(), ObjectId(), ObjectId()
        post = {"_id": post_id, "spaceId": ObjectId(), "spaceType": "TOPIC",
                "author": {"userId": ObjectId()}}
        comment = {"_id": comment_id, "postId": post_id,
                   "author": {"userId": author_id}, "isCorrect": False}
        actor = {"_id": author_id, "role": "STUDENT"}
        fake_db = MagicMock()
        fake_db.posts.find_one.return_value = post
        fake_db.comments.find_one.side_effect = [comment, None]
        fake_db.comments.delete_one.return_value.deleted_count = 1
        fake_db.posts.update_one.return_value.matched_count = 1

        with patch.object(store, "database", fake_db), \
             patch.object(store, "client", MagicMock()):
            store.delete_comment(post_id, comment_id, actor)
            with self.assertRaises(store.EntityNotFound):
                store.delete_comment(post_id, comment_id, actor)

        fake_db.comments.delete_one.assert_called_once_with(
            {"_id": comment_id, "postId": post_id}, session=fake_db.comments.delete_one.call_args.kwargs["session"])
        fake_db.posts.update_one.assert_called_once()
        self.assertEqual(fake_db.posts.update_one.call_args.args, (
            {"_id": post_id, "commentCount": {"$gt": 0}},
            {"$inc": {"commentCount": -1}},
        ))

    def test_delete_correct_comment_decrements_both_counts(self):
        post_id, comment_id, author_id = ObjectId(), ObjectId(), ObjectId()
        post = {"_id": post_id, "spaceId": ObjectId(), "spaceType": "TOPIC",
                "author": {"userId": ObjectId()}}
        comment = {"_id": comment_id, "postId": post_id, "isCorrect": True,
                   "author": {"userId": author_id}}
        fake_db = MagicMock()
        fake_db.posts.find_one.return_value = post
        fake_db.comments.find_one.return_value = comment
        fake_db.comments.delete_one.return_value.deleted_count = 1
        fake_db.posts.update_one.return_value.matched_count = 1
        with patch.object(store, "database", fake_db), \
             patch.object(store, "client", MagicMock()):
            store.delete_comment(post_id, comment_id,
                                 {"_id": author_id, "role": "STUDENT"})
        self.assertEqual(fake_db.posts.update_one.call_args.args, (
            {"_id": post_id, "commentCount": {"$gt": 0},
             "correctCommentCount": {"$gt": 0}},
            {"$inc": {"commentCount": -1, "correctCommentCount": -1}},
        ))

    def test_delete_comment_rejects_comment_from_another_post(self):
        post_id, comment_id, actor_id = ObjectId(), ObjectId(), ObjectId()
        post = {"_id": post_id, "spaceId": ObjectId(), "spaceType": "TOPIC",
                "author": {"userId": actor_id}}
        fake_db = MagicMock()
        fake_db.posts.find_one.return_value = post
        fake_db.comments.find_one.return_value = None
        with patch.object(store, "database", fake_db), \
             patch.object(store, "client", MagicMock()):
            with self.assertRaises(store.EntityNotFound):
                store.delete_comment(post_id, comment_id, {"_id": actor_id, "role": "STUDENT"})
        self.assertEqual(fake_db.comments.find_one.call_args.args[0],
                         {"_id": comment_id, "postId": post_id})
        fake_db.posts.update_one.assert_not_called()

    def test_delete_post_cascades_in_same_transaction(self):
        post_id, author_id = ObjectId(), ObjectId()
        post = {"_id": post_id, "spaceId": ObjectId(), "spaceType": "TOPIC",
                "author": {"userId": author_id}}
        fake_db = MagicMock()
        fake_db.posts.find_one.return_value = post
        fake_db.posts.delete_one.return_value.deleted_count = 1
        with patch.object(store, "database", fake_db), \
             patch.object(store, "client", MagicMock()):
            deleted = store.delete_post(post_id, {"_id": author_id, "role": "STUDENT"})
        self.assertEqual(deleted, post)
        session = fake_db.posts.delete_one.call_args.kwargs["session"]
        fake_db.comments.delete_many.assert_called_once_with({"postId": post_id}, session=session)

    def test_delete_comment_requires_author_moderator_or_admin(self):
        post_id, comment_id = ObjectId(), ObjectId()
        post = {"_id": post_id, "spaceId": ObjectId(), "spaceType": "SUBJECT_CLASS",
                "author": {"userId": ObjectId()}}
        comment = {"_id": comment_id, "postId": post_id,
                   "author": {"userId": ObjectId()}}
        fake_db = MagicMock()
        fake_db.posts.find_one.return_value = post
        fake_db.comments.find_one.return_value = comment
        with patch.object(store, "database", fake_db), \
             patch.object(store, "client", MagicMock()):
            with self.assertRaises(store.PermissionDenied):
                store.delete_comment(post_id, comment_id,
                                     {"_id": ObjectId(), "role": "STUDENT"})
        fake_db.comments.delete_one.assert_not_called()
        fake_db.posts.update_one.assert_not_called()

    def test_teacher_can_delete_comment_in_managed_space(self):
        post_id, comment_id, teacher_id = ObjectId(), ObjectId(), ObjectId()
        post = {"_id": post_id, "spaceId": ObjectId(), "spaceType": "SUBJECT_CLASS",
                "author": {"userId": ObjectId()}}
        comment = {"_id": comment_id, "postId": post_id,
                   "author": {"userId": ObjectId()}}
        fake_db = MagicMock()
        fake_db.posts.find_one.return_value = post
        fake_db.comments.find_one.return_value = comment
        fake_db.subject_classes.find_one.return_value = {"_id": post["spaceId"]}
        fake_db.comments.delete_one.return_value.deleted_count = 1
        fake_db.posts.update_one.return_value.matched_count = 1
        with patch.object(store, "database", fake_db), \
             patch.object(store, "client", MagicMock()):
            store.delete_comment(post_id, comment_id,
                                 {"_id": teacher_id, "role": "TEACHER"})
        self.assertEqual(fake_db.subject_classes.find_one.call_args.args[0],
                         {"_id": post["spaceId"], "teacherId": teacher_id})
        fake_db.comments.delete_one.assert_called_once()

    def test_admin_delete_bypasses_space_lookup(self):
        post_id, admin_id = ObjectId(), ObjectId()
        post = {"_id": post_id, "spaceId": ObjectId(), "spaceType": "TOPIC",
                "author": {"userId": ObjectId()}}
        fake_db = MagicMock()
        fake_db.posts.find_one.return_value = post
        fake_db.posts.delete_one.return_value.deleted_count = 1
        with patch.object(store, "database", fake_db), \
             patch.object(store, "client", MagicMock()):
            store.delete_post(post_id, {"_id": admin_id, "role": "ADMIN"})
        fake_db.topics.find_one.assert_not_called()
        fake_db.posts.delete_one.assert_called_once()

    def test_approve_rejects_comment_from_other_post(self):
        post = {"_id": ObjectId(), "spaceId": ObjectId(), "spaceType": "TOPIC"}
        comment_id = ObjectId()
        actor = {"_id": ObjectId(), "role": "TEACHER"}
        fake_db = MagicMock()
        fake_db.posts.find_one.return_value = post
        fake_db.comments.find_one_and_update.return_value = None
        with patch.object(store, "database", fake_db), patch.object(store, "client", MagicMock()), \
             patch.object(store, "_can_moderate_post", return_value=True):
            with self.assertRaises(store.ConflictError):
                store.set_correct(post["_id"], comment_id, True, actor)
        self.assertEqual(
            fake_db.comments.find_one_and_update.call_args.args[0]["postId"], post["_id"]
        )
        fake_db.posts.update_one.assert_not_called()

    def test_moderation_updates_comment_and_counter_in_same_transaction(self):
        post = {"_id": ObjectId(), "spaceId": ObjectId(), "spaceType": "TOPIC"}
        comment_id = ObjectId()
        actor = {"_id": ObjectId(), "role": "TEACHER"}
        fake_db = MagicMock()
        fake_db.posts.find_one.return_value = post
        fake_db.comments.find_one_and_update.return_value = {"_id": comment_id}
        fake_db.posts.update_one.return_value.matched_count = 1
        fake_client = MagicMock()
        session = fake_client.start_session.return_value.__enter__.return_value
        with patch.object(store, "database", fake_db), patch.object(store, "client", fake_client), \
             patch.object(store, "_can_moderate_post", return_value=True):
            store.set_correct(post["_id"], comment_id, True, actor)
            store.set_correct(post["_id"], comment_id, False, actor)
        self.assertEqual(session.start_transaction.call_count, 2)
        self.assertEqual(fake_db.comments.find_one_and_update.call_args_list, [
            call({"_id": comment_id, "postId": post["_id"], "isCorrect": not state},
                 {"$set": {"isCorrect": state}}, session=session,
                 return_document=store.ReturnDocument.AFTER)
            for state in (True, False)
        ])
        self.assertEqual(fake_db.posts.update_one.call_args_list, [
            call({"_id": post["_id"]}, {"$inc": {"correctCommentCount": 1}}, session=session),
            call({"_id": post["_id"], "correctCommentCount": {"$gt": 0}},
                 {"$inc": {"correctCommentCount": -1}}, session=session),
        ])

    def test_set_correct_requires_assigned_teacher_before_writes(self):
        post = {"_id": ObjectId(), "spaceId": ObjectId(), "spaceType": "TOPIC"}
        fake_db = MagicMock()
        fake_db.posts.find_one.return_value = post
        actors = [
            {"_id": ObjectId(), "role": "STUDENT"},
            {"_id": ObjectId(), "role": "ADMIN"},
            {"_id": ObjectId(), "role": "TEACHER"},
        ]
        with patch.object(store, "database", fake_db), \
             patch.object(store, "client", MagicMock()), \
             patch.object(store, "_can_moderate_post", return_value=False):
            for actor in actors:
                with self.subTest(role=actor["role"]), self.assertRaises(store.PermissionDenied):
                    store.set_correct(post["_id"], ObjectId(), True, actor)
        fake_db.comments.find_one_and_update.assert_not_called()
        fake_db.posts.update_one.assert_not_called()

    def test_teacher_report_aggregates_from_all_students_in_class(self):
        teacher_id = ObjectId()
        space_id = ObjectId()
        space = {"_id": space_id, "teacherId": teacher_id, "targetClass": "10A1"}
        expected = [{"name": "Học sinh", "username": "hs00001", "posts": 0,
                     "resolvedPosts": 0, "comments": 0, "correctComments": 0}]
        fake_db = MagicMock()
        fake_db.users.aggregate.return_value = expected

        with patch.object(store, "database", fake_db), \
             patch.object(store, "get_space", return_value=space):
            rows = store.teacher_report(teacher_id, "SUBJECT_CLASS", space_id)

        self.assertEqual(rows, expected)
        pipeline = fake_db.users.aggregate.call_args.args[0]
        self.assertEqual(pipeline[0], {"$match": {"role": "STUDENT", "class": "10A1"}})
        self.assertEqual([stage["$lookup"]["from"] for stage in pipeline if "$lookup" in stage],
                         ["posts", "comments"])
        fake_db.posts.aggregate.assert_not_called()
        fake_db.comments.aggregate.assert_not_called()
        comment_pipeline = pipeline[3]["$lookup"]["pipeline"]
        self.assertEqual(comment_pipeline[1]["$lookup"]["from"], "posts")
        self.assertEqual(comment_pipeline[1]["$lookup"]["pipeline"], [
            {"$match": {"spaceId": space_id, "spaceType": "SUBJECT_CLASS"}},
            {"$project": {"_id": 1}},
        ])
        post_group = pipeline[2]["$lookup"]["pipeline"][1]["$group"]
        self.assertEqual(post_group["resolvedPosts"]["$sum"]["$cond"][0],
                         {"$gt": ["$correctCommentCount", 0]})

    def test_assign_teacher_uses_explicit_subject(self):
        space = {"_id": ObjectId(), "subject": "Tiếng Anh",
                 "targetClass": "10A1"}
        teacher = {"_id": ObjectId(), "role": "TEACHER", "subject": "Tiếng Anh",
                   "fullName": "Giáo viên"}
        fake_db = MagicMock()
        with patch.object(store, "database", fake_db), \
             patch.object(store, "get_space", return_value=space), \
             patch.object(store, "get_user", return_value=teacher):
            store.assign_teacher("SUBJECT_CLASS", space["_id"], teacher["_id"])
        fake_db.subject_classes.update_one.assert_called_once()

    def test_assign_teacher_rejects_wrong_subject_and_non_teacher(self):
        space = {"_id": ObjectId(), "subject": "Tiếng Anh"}
        teacher = {"_id": ObjectId(), "role": "TEACHER", "subject": "Toán"}
        fake_db = MagicMock()
        with patch.object(store, "database", fake_db), \
             patch.object(store, "get_space", return_value=space), \
             patch.object(store, "get_user") as get_user:
            for candidate in (teacher, {**teacher, "role": "STUDENT", "subject": "Tiếng Anh"}):
                get_user.return_value = candidate
                with self.subTest(role=candidate["role"]), self.assertRaises(store.InvalidInput):
                    store.assign_teacher("SUBJECT_CLASS", space["_id"], candidate["_id"])
        fake_db.subject_classes.update_one.assert_not_called()
        fake_db.topics.update_one.assert_not_called()

    def test_create_topic_rejects_non_teacher(self):
        student = {"_id": ObjectId(), "role": "STUDENT"}
        with patch.object(store, "database") as database, \
             patch.object(store, "get_user", return_value=student):
            with self.assertRaises(store.InvalidInput):
                store.create_topic("Ôn tập", "Mô tả", student["_id"])
        database.topics.insert_one.assert_not_called()

    def test_list_spaces_for_student_uses_their_administrative_class(self):
        fake_db = MagicMock()
        fake_db.subject_classes.find.return_value = [{"subject": "Toán", "targetClass": "10A1"}]
        fake_db.topics.find.return_value.sort.return_value = [{"title": "Chủ đề chung"}]
        with patch.object(store, "database", fake_db):
            classes, topics = store.list_spaces({"role": "STUDENT", "class": "10A1"})
        fake_db.subject_classes.find.assert_called_once_with({"targetClass": "10A1"})
        self.assertEqual(classes, [{"subject": "Toán", "targetClass": "10A1"}])
        self.assertEqual(topics, [{"title": "Chủ đề chung"}])

    def test_post_filters_use_correct_comment_count(self):
        fake_db = MagicMock()
        fake_db.posts.find.return_value.sort.return_value.skip.return_value.limit.return_value = []
        with patch.object(store, "database", fake_db):
            store.list_posts("TOPIC", ObjectId(), status="unanswered")
            unanswered = fake_db.posts.find.call_args.args[0]
            store.list_posts("TOPIC", ObjectId(), status="resolved")
            resolved = fake_db.posts.find.call_args.args[0]
        self.assertEqual(unanswered["correctCommentCount"], 0)
        self.assertEqual(resolved["correctCommentCount"], {"$gt": 0})

    def test_post_search_escapes_regex_and_scopes_results_to_space(self):
        space_id = ObjectId()
        fake_db = MagicMock()
        cursor = fake_db.posts.find.return_value
        cursor.sort.return_value.skip.return_value.limit.return_value = []
        with patch.object(store, "database", fake_db):
            store.list_posts("TOPIC", space_id, search="a+b", status="resolved", page=2)
        fake_db.posts.find.assert_called_once_with({
            "spaceType": "TOPIC", "spaceId": space_id, "correctCommentCount": {"$gt": 0},
            "$or": [{"title": {"$regex": r"a\+b", "$options": "i"}},
                    {"content": {"$regex": r"a\+b", "$options": "i"}}],
        })
        cursor.sort.assert_called_once_with([("createdAt", -1), ("_id", -1)])
        cursor.sort.return_value.skip.assert_called_once_with(store.POSTS_PER_PAGE)
        cursor.sort.return_value.skip.return_value.limit.assert_called_once_with(store.POSTS_PER_PAGE + 1)

    def test_list_posts_rejects_invalid_page_and_missing_mine_before_query(self):
        fake_db = MagicMock()
        with patch.object(store, "database", fake_db):
            for page in (0, -1):
                with self.subTest(page=page), self.assertRaises(store.InvalidInput):
                    store.list_posts("TOPIC", ObjectId(), page=page)
            for mine in (None, ""):
                with self.subTest(mine=mine), self.assertRaises(store.InvalidInput):
                    store.list_posts("TOPIC", ObjectId(), status="mine", mine=mine)
        fake_db.posts.find.assert_not_called()

    def test_list_my_posts_filters_by_author_in_requested_space(self):
        space_id, author_id = ObjectId(), ObjectId()
        with patch.object(store, "database") as database:
            store.list_posts("SUBJECT_CLASS", space_id, status="mine", mine=str(author_id))
        database.posts.find.assert_called_once_with({
            "spaceType": "SUBJECT_CLASS", "spaceId": space_id, "author.userId": author_id,
        })

    def test_teacher_report_rejects_topic_before_query(self):
        teacher_id = ObjectId()
        fake_db = MagicMock()
        with patch.object(store, "database", fake_db), \
             patch.object(store, "get_space") as get_space:
            with self.assertRaises(store.InvalidInput):
                store.teacher_report(teacher_id, "TOPIC", ObjectId())
        get_space.assert_not_called()
        fake_db.users.aggregate.assert_not_called()

    def test_teacher_report_rejects_class_assigned_to_another_teacher(self):
        space = {"_id": ObjectId(), "teacherId": ObjectId(), "targetClass": "10A1"}
        with patch.object(store, "database") as database, \
             patch.object(store, "get_space", return_value=space):
            with self.assertRaises(store.PermissionDenied):
                store.teacher_report(ObjectId(), "SUBJECT_CLASS", space["_id"])
        database.users.aggregate.assert_not_called()

    def test_ensure_indexes_skips_existing_definitions(self):
        fake_db = MagicMock()
        fake_db.__getitem__.side_effect = lambda name: getattr(fake_db, name)
        with patch("ensure_indexes.INDEXES", {"users": [
            ("username_1", [("username", 1)], True)
        ]}):
            fake_db.users.index_information.return_value = {
                "username_1": {"key": [("username", 1)], "unique": True}
            }
            ensure_indexes(fake_db)
        fake_db.users.create_index.assert_not_called()

    def test_ensure_indexes_creates_missing_and_rejects_mismatched_definition(self):
        fake_db = MagicMock()
        fake_db.__getitem__.return_value = fake_db.users
        index = ("username_1", [("username", 1)], True)
        fake_db.users.index_information.side_effect = [
            {}, {"username_1": {"key": [("username", 1)], "unique": False}},
        ]
        with patch("ensure_indexes.INDEXES", {"users": [index]}), patch("builtins.print"):
            ensure_indexes(fake_db)
            with self.assertRaisesRegex(RuntimeError, r"users\.username_1"):
                ensure_indexes(fake_db)
        fake_db.users.create_index.assert_called_once_with(
            [("username", 1)], name="username_1", unique=True)


if __name__ == "__main__":
    unittest.main()
