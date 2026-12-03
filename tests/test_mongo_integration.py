"""Run with MONGO_TEST_URI set to a local MongoDB replica set for integration tests."""

import os
import unittest
from unittest.mock import patch
from uuid import uuid4

from bson import ObjectId
from pymongo import MongoClient
from pymongo.uri_parser import parse_uri

with patch.dict(os.environ, {"MONGODB_URI": "mongodb://unit-test.invalid:27017"}):
    from api import db as store


MONGO_TEST_URI = os.environ.get("MONGO_TEST_URI")


@unittest.skipUnless(MONGO_TEST_URI, "Set MONGO_TEST_URI to a local MongoDB replica set")
class MongoIntegrationTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not MONGO_TEST_URI.startswith("mongodb://"):
            raise ValueError("MONGO_TEST_URI must use mongodb:// with a single loopback host")
        nodes = parse_uri(MONGO_TEST_URI)["nodelist"]
        if len(nodes) != 1 or nodes[0][0] not in {"127.0.0.1", "::1", "localhost"}:
            raise ValueError("MONGO_TEST_URI must use a single loopback host")
        cls.client = MongoClient(MONGO_TEST_URI, directConnection=True, serverSelectionTimeoutMS=5000)
        cls.addClassCleanup(cls.client.close)
        hello = cls.client.admin.command("hello")
        if not hello.get("setName") or not hello.get("isWritablePrimary"):
            raise ValueError("MONGO_TEST_URI must point to the primary of a local replica set")

    def setUp(self):
        self.database = self.client[f"mini_qa_test_{uuid4().hex}"]
        self.addCleanup(self.client.drop_database, self.database.name)
        self.enter_store_patch("database", self.database)
        self.enter_store_patch("client", self.client)
        self.teacher = {"_id": ObjectId(), "fullName": "Giáo viên", "role": "TEACHER"}
        self.student = {"_id": ObjectId(), "username": "hs-active", "fullName": "Học sinh",
                        "role": "STUDENT", "class": "10A1"}
        self.space = {"_id": ObjectId(), "subject": "Toán", "targetClass": "10A1",
                      "teacherId": self.teacher["_id"]}
        self.database.subject_classes.insert_one(self.space)

    def enter_store_patch(self, name, value):
        patcher = patch.object(store, name, value)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_reply_transaction_rolls_back_insert_if_parent_is_missing(self):
        missing_post = {"_id": ObjectId()}
        with self.assertRaises(store.EntityNotFound):
            store.create_comment(missing_post, self.student, "Phản hồi")
        self.assertEqual(self.database.comments.count_documents({"postId": missing_post["_id"]}), 0)

    def test_moderation_guards_duplicate_approval_and_rolls_back_failed_unmark(self):
        post_id = store.create_post("SUBJECT_CLASS", self.space["_id"], self.student,
                                    "Câu hỏi", "Nội dung")
        comment_id = store.create_comment({"_id": post_id}, self.student, "Lời giải")
        store.set_correct(post_id, comment_id, True, self.teacher)
        with self.assertRaises(store.ConflictError):
            store.set_correct(post_id, comment_id, True, self.teacher)
        self.assertEqual(self.database.posts.find_one({"_id": post_id})["correctCommentCount"], 1)

        # Force the counter guard to fail after the transaction changes the comment.
        self.database.posts.update_one({"_id": post_id}, {"$set": {"correctCommentCount": 0}})
        with self.assertRaises(store.ConflictError):
            store.set_correct(post_id, comment_id, False, self.teacher)
        self.assertTrue(self.database.comments.find_one({"_id": comment_id})["isCorrect"])

        self.database.posts.update_one({"_id": post_id}, {"$set": {"correctCommentCount": 1}})
        store.set_correct(post_id, comment_id, False, self.teacher)
        self.assertFalse(self.database.comments.find_one({"_id": comment_id})["isCorrect"])
        self.assertEqual(self.database.posts.find_one({"_id": post_id})["correctCommentCount"], 0)

    def test_report_includes_inactive_students_and_excludes_activity_in_other_spaces(self):
        inactive = {**self.student, "_id": ObjectId(), "username": "hs-inactive", "fullName": "Chưa tham gia"}
        outsider = {**self.student, "_id": ObjectId(), "username": "hs-outsider", "class": "11A1"}
        self.database.users.insert_many([self.student, inactive, outsider, self.teacher])
        other_space = {**self.space, "_id": ObjectId(), "subject": "Tiếng Anh"}
        topic_id = self.database.topics.insert_one({"title": "Chủ đề chung"}).inserted_id
        self.database.subject_classes.insert_one(other_space)

        for space_type, space_id in (("SUBJECT_CLASS", self.space["_id"]),
                                     ("SUBJECT_CLASS", other_space["_id"]), ("TOPIC", topic_id)):
            post_id = store.create_post(space_type, space_id, self.student, "Câu hỏi", "Nội dung")
            comment_id = store.create_comment({"_id": post_id}, self.student, "Lời giải")
            if space_id != topic_id:
                store.set_correct(post_id, comment_id, True, self.teacher)

        rows = store.teacher_report(self.teacher["_id"], "SUBJECT_CLASS", self.space["_id"])
        self.assertEqual(rows, [
            {"name": self.student["fullName"], "username": self.student["username"],
             "posts": 1, "resolvedPosts": 1, "comments": 1, "correctComments": 1},
            {"name": inactive["fullName"], "username": inactive["username"],
             "posts": 0, "resolvedPosts": 0, "comments": 0, "correctComments": 0},
        ])
