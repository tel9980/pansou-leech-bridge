import pansou_bridge as bridge


class FakeResp:
    def __init__(self, data):
        self._data = data

    def raise_for_status(self):
        return None

    def json(self):
        return self._data


class FakeSession:
    def __init__(self, post_data=None, get_data=None):
        self.post_data = post_data
        self.get_data = get_data
        self.posts = []

    def post(self, url, json=None, timeout=None):
        self.posts.append((url, json))
        return FakeResp(self.post_data)

    def get(self, url, timeout=None):
        return FakeResp(self.get_data)


def _client(post_data=None, get_data=None):
    cfg = bridge.Config(pansou_url="http://pansou:8888")
    client = bridge.PansouClient(cfg)
    client.session = FakeSession(post_data=post_data, get_data=get_data)  # type: ignore[assignment]
    return client


def test_search_extracts_from_both_shapes_and_dedupes():
    client = _client(post_data={
        "merged_by_type": {
            "quark": [{"url": "https://pan.quark.cn/s/aaa", "password": ""}],
            "baidu": [
                {"url": "https://pan.baidu.com/s/bbb", "password": "x1"},
                {"url": "https://pan.baidu.com/s/bbb", "password": "x1"},
            ],
        },
        "results": [
            {"links": [{"url": "https://pan.quark.cn/s/aaa", "password": ""}]},
            {"links": [{"url": "https://pan.aliyun.com/s/ccc", "type": "aliyun",
                        "password": "p2", "work_title": "movie"}]},
        ],
    })
    links = client.search("速度与激情")
    assert [link["url"] for link in links] == [
        "https://pan.quark.cn/s/aaa",
        "https://pan.baidu.com/s/bbb",
        "https://pan.aliyun.com/s/ccc",
    ]
    assert links[1]["password"] == "x1"
    assert links[2]["note"] == "movie"
    assert links[2]["type"] == "aliyun"

    url, payload = client.session.posts[0]
    assert url == "http://pansou:8888/api/search"
    assert payload["kw"] == "速度与激情"
    assert payload["res"] == "merge"


def test_search_payload_includes_filters():
    cfg = bridge.Config(
        pansou_url="http://pansou:8888",
        cloud_types=["quark"],
        channels=["ch1"],
        plugins=["p1"],
        filter_include=["合集"],
        filter_exclude=["预告"],
    )
    client = bridge.PansouClient(cfg)
    fake = FakeSession(post_data={})
    client.session = fake  # type: ignore[assignment]
    client.search("kw")
    _, payload = fake.posts[0]
    assert payload["cloud_types"] == ["quark"]
    assert payload["channels"] == ["ch1"]
    assert payload["plugins"] == ["p1"]
    assert payload["filter"] == {"include": ["合集"], "exclude": ["预告"]}


def test_health():
    client = _client(get_data={"channels_count": 12, "plugin_count": 5})
    assert client.health() == {"channels_count": 12, "plugin_count": 5}
