"""In-memory AWS stand-ins that behave like the real services for the parts this project uses.
Shared by poison_demo.py and local_e2e.py. FakeDDB really evaluates DynamoDB condition expressions,
so the control Lambda's leasing and fencing logic is exercised, not mocked."""
import re, threading, time

from helpers import ClientError


def ccf():
    return ClientError({"Error": {"Code": "ConditionalCheckFailedException"}})


class FakeS3:
    """Write-once PUT (If-None-Match), HEAD, GET; presigned URLs are capabilities."""

    def __init__(self):
        self.objects, self.grants, self.lock = {}, {}, threading.Lock()

    def generate_presigned_url(self, op, Params, ExpiresIn):
        with self.lock:
            url = f"s3://grant/{len(self.grants)}"
            self.grants[url] = (op, Params)
        return url

    def head_object(self, Bucket, Key):
        if Key not in self.objects:
            raise ClientError({"Error": {"Code": "404"}})
        data, meta = self.objects[Key]
        return {"ContentLength": len(data), "Metadata": meta}

    def put(self, url, data, headers):
        headers = {k.lower(): v for k, v in headers.items()}
        op, p = self.grants[url]
        assert op == "put_object"
        with self.lock:
            if "if-none-match" in headers and p["Key"] in self.objects:
                return 412
            meta = {"sha256": headers["x-amz-meta-sha256"]} if "x-amz-meta-sha256" in headers else {}
            self.objects[p["Key"]] = (data, meta)
        return 200

    def get(self, url):
        op, p = self.grants[url]
        assert op == "get_object"
        return self.objects[p["Key"]][0]


def _val(v):
    return int(v["N"]) if "N" in v else v["S"]


class _Missing:
    def __lt__(self, o): return False
    def __gt__(self, o): return False
    def __eq__(self, o): return False
    def __ne__(self, o): return True


class FakeDDB:
    """Just enough DynamoDB: get/put/update with ConditionExpression, SET and REMOVE."""

    def __init__(self):
        self.items, self.lock = {}, threading.Lock()

    @staticmethod
    def _k(key):
        return key["pk"]["S"]

    def _check(self, item, cond, names, values):
        if not cond:
            return True
        env = {"_ne": lambda a: a not in (item or {}),
               "_a": lambda a: _val(item[a]) if item and a in item else _Missing(),
               "_v": lambda v: _val(values[v])}
        expr = re.sub(r"attribute_not_exists\((#?\w+)\)", lambda m: f"_ne('{names.get(m.group(1), m.group(1))}')", cond)
        expr = re.sub(r":\w+", lambda m: f"_v('{m.group(0)}')", expr)

        def attr(m):
            t = m.group(0)
            if t in ("AND", "OR"):
                return t.lower()
            if t in ("_ne", "_v", "_a") or t.startswith(("_ne", "_v")):
                return t
            return f"_a('{names.get(t, t)}')"
        expr = re.sub(r"(?<![\w'])#?[A-Za-z_]\w*(?!['\w(])", attr, expr)
        expr = expr.replace("<>", "!=").replace(" = ", " == ")
        return bool(eval(expr, {"__builtins__": {}}, env))

    def get_item(self, TableName, Key, ConsistentRead=False):
        with self.lock:
            item = self.items.get(self._k(Key))
            return {"Item": dict(item)} if item else {}

    def put_item(self, TableName, Item, ConditionExpression=None, **_):
        with self.lock:
            cur = self.items.get(self._k(Item))
            if not self._check(cur, ConditionExpression, {}, {}):
                raise ccf()
            self.items[self._k(Item)] = dict(Item)

    def update_item(self, TableName, Key, UpdateExpression, ConditionExpression=None,
                    ExpressionAttributeNames=None, ExpressionAttributeValues=None):
        names, values = ExpressionAttributeNames or {}, ExpressionAttributeValues or {}
        with self.lock:
            cur = self.items.get(self._k(Key))
            if not self._check(cur, ConditionExpression, names, values):
                raise ccf()
            item = dict(cur or Key)
            set_part, _, rem_part = UpdateExpression.partition(" REMOVE ")
            for assign in re.split(r",\s*(?=[#\w]+ = )", set_part.replace("SET ", "", 1)) if set_part.strip() else []:
                a, v = [x.strip() for x in assign.split("=", 1)]
                item[names.get(a, a)] = values[v]
            for a in [x.strip() for x in rem_part.split(",")] if rem_part else []:
                item.pop(names.get(a, a), None)
            self.items[self._k(Key)] = item


class FakeSQS:
    """Visibility timeouts, receive counts and SentTimestamp, like SQS standard queues."""

    def __init__(self):
        self.msgs, self.lock, self.seq = [], threading.Lock(), 0

    def send(self, body):
        with self.lock:
            self.seq += 1
            self.msgs.append({"id": f"m{self.seq}", "body": body, "visible_at": 0.0, "count": 0,
                              "sent_ms": int(time.time() * 1000), "handle": None})

    def receive(self, n, wait, visibility=120):
        end = time.time() + wait
        while True:
            with self.lock:
                out = []
                for m in self.msgs:
                    if m["visible_at"] <= time.time() and len(out) < n:
                        m["count"] += 1
                        m["visible_at"] = time.time() + visibility
                        m["handle"] = f"{m['id']}-{m['count']}"
                        out.append({"id": m["id"], "handle": m["handle"], "body": m["body"],
                                    "receive_count": m["count"], "sent_ms": m["sent_ms"]})
            if out or time.time() >= end:
                return out
            time.sleep(0.02)

    def _find(self, m):
        return next((x for x in self.msgs if x["id"] == m["id"]), None)

    def delete(self, m):
        with self.lock:
            x = self._find(m)
            if x:
                self.msgs.remove(x)

    def set_visibility(self, m, seconds):
        with self.lock:
            x = self._find(m)
            if x:
                x["visible_at"] = time.time() + seconds

    def depth(self):
        with self.lock:
            return len(self.msgs)
