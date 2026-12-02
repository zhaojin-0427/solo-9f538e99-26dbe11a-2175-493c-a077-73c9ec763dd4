"""Flask 应用端到端流程测试（使用临时 SQLite 库）。"""

import sqlite3
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import create_app


@pytest.fixture()
def client(tmp_path):
    db_path = str(tmp_path / "test.db")
    app = create_app(db_path=db_path)
    app.config["TESTING"] = True
    with app.test_client() as c:
        c.db_path = db_path
        yield c


def q(sql, db_path, args=()):
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    rows = conn.execute(sql, args).fetchall()
    conn.close()
    return rows


def add_block(client, name, color, hexv="#888888"):
    return client.post("/blocks/add",
                       data={"name": name, "color": color, "hex": hexv})


def toggle(client, bid, x, y):
    return client.post(f"/blocks/{bid}/toggle_cell", json={"x": x, "y": y})


def observe(client, x, y, color):
    return client.post("/observe/set", json={"x": x, "y": y, "color": color})


def block_ids(client):
    return [r["id"] for r in q("SELECT id FROM blocks ORDER BY id", client.db_path)]


def test_full_flow_conclusion_collect_withdraw_review(client):
    add_block(client, "版甲", "红", "#cc0000")
    add_block(client, "版乙", "蓝", "#0000cc")
    a, b = block_ids(client)

    # 两块版都印 (0,0)
    assert toggle(client, a, 0, 0).get_json()["ok"]
    assert toggle(client, b, 0, 0).get_json()["ok"]

    # 观测 (0,0)=蓝 -> 乙必晚于甲
    assert observe(client, 0, 0, "蓝").get_json()["ok"]

    # 查询：甲先于乙，结论确定
    html = client.get(f"/query?a={a}&b={b}").get_data(as_text=True)
    assert "都先于" in html and "版甲" in html and "收进展签" in html

    # 收进展签
    client.post("/label/collect", data={"a_id": a, "b_id": b})
    html = client.get("/label").get_data(as_text=True)
    assert "版甲" in html and "先于" in html and "版乙" in html
    entries = q("SELECT * FROM label_entries", client.db_path)
    assert len(entries) == 1 and entries[0]["status"] == "active"

    # 改观测为红 -> 先后反转，原结论失去依据 -> 撤下并标待复核
    assert observe(client, 0, 0, "红").get_json()["ok"]
    entries = q("SELECT * FROM label_entries", client.db_path)
    assert entries[0]["status"] == "pending"
    html = client.get("/label").get_data(as_text=True)
    assert "展签暂无结论" in html
    html = client.get("/blocks").get_data(as_text=True)
    assert "待复核" in html and "相反" in html

    # 复核：当前支持相反先后，维持待复核
    eid = entries[0]["id"]
    client.post(f"/label/{eid}/review")
    assert q("SELECT status FROM label_entries", client.db_path)[0]["status"] == "pending"

    # 观测改回蓝 -> 复核通过，重新收进展签
    assert observe(client, 0, 0, "蓝").get_json()["ok"]
    client.post(f"/label/{eid}/review")
    assert q("SELECT status FROM label_entries", client.db_path)[0]["status"] == "active"
    html = client.get("/label").get_data(as_text=True)
    assert "版甲" in html and "先于" in html


def test_unsat_observation_rolled_back(client):
    add_block(client, "版甲", "红", "#cc0000")
    (a,) = block_ids(client)
    assert toggle(client, a, 0, 0).get_json()["ok"]

    # 观测一个没有任何版能印出的颜色 -> 无解 -> 退回
    res = observe(client, 0, 0, "蓝").get_json()
    assert not res["ok"] and "退回" in res["msg"]
    assert q("SELECT * FROM observations", client.db_path) == []

    # 正常观测不受影响
    assert observe(client, 0, 0, "红").get_json()["ok"]
    assert len(q("SELECT * FROM observations", client.db_path)) == 1


def test_unsat_block_edit_rolled_back(client):
    add_block(client, "版甲", "红", "#cc0000")
    (a,) = block_ids(client)
    assert toggle(client, a, 0, 0).get_json()["ok"]
    assert observe(client, 0, 0, "红").get_json()["ok"]

    # 把唯一的版改成绿色 -> 观测红无解 -> 退回，墨色保持红
    client.post(f"/blocks/{a}/update",
                data={"name": "版甲", "color": "绿", "hex": "#00cc00"})
    row = q("SELECT color FROM blocks", client.db_path)[0]
    assert row["color"] == "红"


def test_undetermined_query_shows_two_orders(client):
    add_block(client, "版甲", "红", "#cc0000")
    add_block(client, "版乙", "蓝", "#0000cc")
    a, b = block_ids(client)
    toggle(client, a, 0, 0)
    toggle(client, b, 1, 1)
    observe(client, 0, 0, "红")
    observe(client, 1, 1, "蓝")

    html = client.get(f"/query?a={a}&b={b}").get_data(as_text=True)
    assert "先后不能确定" in html
    assert "印序甲" in html and "印序乙" in html
    # 两条完整印序都列出两块版
    assert html.count("版甲") >= 2 and html.count("版乙") >= 2


def test_delete_block_withdraws_label_entry(client):
    add_block(client, "版甲", "红", "#cc0000")
    add_block(client, "版乙", "蓝", "#0000cc")
    add_block(client, "版丙", "绿", "#00cc00")
    a, b, c = block_ids(client)
    for bid in (a, b, c):
        toggle(client, bid, 0, 0)
    observe(client, 0, 0, "蓝")   # 乙最晚 -> 甲先于乙、丙先于乙

    client.post("/label/collect", data={"a_id": a, "b_id": b})
    assert q("SELECT status FROM label_entries", client.db_path)[0]["status"] == "active"

    # 删除版甲：观测仍可满足（乙盖丙），删除生效；结论因版已删除而撤下
    client.post(f"/blocks/{a}/delete")
    assert len(q("SELECT * FROM blocks", client.db_path)) == 2
    entry = q("SELECT * FROM label_entries", client.db_path)[0]
    assert entry["status"] == "pending" and "删除" in entry["reason"]


def test_collect_only_when_forced(client):
    add_block(client, "版甲", "红", "#cc0000")
    add_block(client, "版乙", "蓝", "#0000cc")
    a, b = block_ids(client)
    toggle(client, a, 0, 0)
    toggle(client, b, 1, 1)
    # 无观测 -> 先后不能确定 -> 收录请求被拒绝
    client.post("/label/collect", data={"a_id": a, "b_id": b})
    assert q("SELECT * FROM label_entries", client.db_path) == []


def test_collect_idempotent(client):
    add_block(client, "版甲", "红", "#cc0000")
    add_block(client, "版乙", "蓝", "#0000cc")
    a, b = block_ids(client)
    toggle(client, a, 0, 0)
    toggle(client, b, 0, 0)
    observe(client, 0, 0, "蓝")
    client.post("/label/collect", data={"a_id": a, "b_id": b})
    client.post("/label/collect", data={"a_id": a, "b_id": b})
    assert len(q("SELECT * FROM label_entries", client.db_path)) == 1


def test_block_limit_12(client):
    for i in range(12):
        add_block(client, f"版{i + 1}", "墨")
    assert len(q("SELECT * FROM blocks", client.db_path)) == 12
    add_block(client, "版13", "墨")
    assert len(q("SELECT * FROM blocks", client.db_path)) == 12


def test_observe_change_color_and_erase(client):
    add_block(client, "版甲", "红", "#cc0000")
    add_block(client, "版乙", "蓝", "#0000cc")
    a, b = block_ids(client)
    toggle(client, a, 2, 3)
    toggle(client, b, 2, 3)
    assert observe(client, 2, 3, "红").get_json()["ok"]
    # 改色
    assert observe(client, 2, 3, "蓝").get_json()["ok"]
    rows = q("SELECT color FROM observations WHERE x=2 AND y=3", client.db_path)
    assert rows[0]["color"] == "蓝"
    # 擦除
    assert client.post("/observe/erase", json={"x": 2, "y": 3}).get_json()["ok"]
    assert q("SELECT * FROM observations", client.db_path) == []


def test_pages_render(client):
    for path in ("/blocks", "/observe", "/query", "/label"):
        assert client.get(path).status_code == 200


def test_full_grid_12_blocks_save_and_query(client):
    """12 块印版、32x32 全部有观测：保存与查询都正常（回归 RecursionError 500）。"""
    import logic

    colors = ["红", "红", "红", "蓝", "蓝", "蓝",
              "黄", "黄", "绿", "绿", "赭", "赭"]
    for i in range(12):
        add_block(client, f"版{i+1}", colors[i])
    ids = block_ids(client)
    grid = [(x, y) for y in range(32) for x in range(32)]
    # 每块版覆盖一半格子（奇偶交错），确保格格有版着墨
    for i, bid in enumerate(ids):
        for j, (x, y) in enumerate(grid):
            if (j + i) % 2 == 0:
                r = toggle(client, bid, x, y)
                assert r.status_code == 200 and r.get_json()["ok"]
    # 按版序 0..11 后印者定色生成观测，保证可满足
    cell_owners = {}
    for i, bid in enumerate(ids):
        for j, (x, y) in enumerate(grid):
            if (j + i) % 2 == 0:
                cell_owners.setdefault((x, y), []).append(i)
    for cell, owners in cell_owners.items():
        top = owners[-1]
        r = observe(client, cell[0], cell[1], colors[top])
        assert r.status_code == 200 and r.get_json()["ok"], cell
    assert len(q("SELECT * FROM observations", client.db_path)) == 1024

    # 页面渲染不崩
    assert client.get("/observe").status_code == 200
    assert client.get("/blocks").status_code == 200
    # 两版查询：确定则可收录，不确定则给出两条完整印序
    page = client.get(f"/query?a={ids[0]}&b={ids[3]}")
    assert page.status_code == 200
    html = page.get_data(as_text=True)
    assert ("都先于" in html) or ("先后不能确定" in html)
    # 满格下无解退回也走正常 JSON，而不是 500
    r = client.post("/observe/set",
                    json={"x": 0, "y": 0, "color": "无版可印的色"})
    assert r.status_code == 200
    body = r.get_json()
    assert body["ok"] is False and "无解" in body["msg"]
    # 上次保存的格图原样保留
    assert len(q("SELECT * FROM observations", client.db_path)) == 1024
    assert logic  # 导入仅用于保持测试自解释


def test_supplementary_same_color_keeps_label(client):
    """同一组印版覆盖的第二格补记同色：已收录的确定结论继续留在展签。"""
    add_block(client, "版甲", "红", "#cc0000")
    add_block(client, "版乙", "蓝", "#0000cc")
    add_block(client, "版丙", "红", "#cc3333")
    a, b, c = block_ids(client)
    # 三版都印 (0,0)、(1,1)：同色红有甲、丙两块责任版可换
    for cell in ((0, 0), (1, 1)):
        for bid in (a, b, c):
            toggle(client, bid, cell[0], cell[1])
    observe(client, 0, 0, "蓝")           # 乙必晚于甲
    client.post("/label/collect", data={"a_id": a, "b_id": b})
    assert q("SELECT status FROM label_entries", client.db_path)[0]["status"] == "active"

    # 给另一格补记同样的墨色（两格由同一组版覆盖）：结论仍成立，展签保留
    assert observe(client, 1, 1, "蓝").get_json()["ok"]
    entry = q("SELECT * FROM label_entries", client.db_path)[0]
    assert entry["status"] == "active"
    html = client.get("/label").get_data(as_text=True)
    assert "版甲" in html and "先于" in html

    # 两格都改为红：混合状态本身无解，先擦再标；最终可满足（甲或丙垫后），
    # 但甲乙先后不再确定 -> 结论转待复核
    assert client.post("/observe/erase",
                       json={"x": 0, "y": 0}).get_json()["ok"]
    assert client.post("/observe/erase",
                       json={"x": 1, "y": 1}).get_json()["ok"]
    assert observe(client, 0, 0, "红").get_json()["ok"]
    assert observe(client, 1, 1, "红").get_json()["ok"]
    entry = q("SELECT * FROM label_entries", client.db_path)[0]
    assert entry["status"] == "pending"


def test_timeout_is_distinct_from_unsat_and_rolls_back(client, monkeypatch):
    """校验未完成（超时）与确实无解分别提示，两种情况都保留旧格图与展签。"""
    import logic

    add_block(client, "版甲", "红", "#cc0000")
    add_block(client, "版乙", "蓝", "#0000cc")
    a, b = block_ids(client)
    toggle(client, a, 0, 0)
    toggle(client, b, 0, 0)
    observe(client, 0, 0, "蓝")
    client.post("/label/collect", data={"a_id": a, "b_id": b})

    # 1) 确实无解：提示含“无解”，数据回滚
    r = observe(client, 5, 5, "无人能印的色")
    body = r.get_json()
    assert body["ok"] is False and "无解" in body["msg"]
    assert len(q("SELECT * FROM observations", client.db_path)) == 1
    assert q("SELECT status FROM label_entries", client.db_path)[0]["status"] == "active"

    # 2) 校验超时：提示含“校验未完成”，数据同样回滚，展签一条不动
    def boom(*_a, **_kw):
        raise logic.SearchBudgetExceeded()
    monkeypatch.setattr(logic, "has_solution", boom)
    r = observe(client, 2, 2, "红")
    body = r.get_json()
    assert r.status_code == 200 and body["ok"] is False
    assert "校验未完成" in body["msg"] and "无解" not in body["msg"]
    assert len(q("SELECT * FROM observations", client.db_path)) == 1
    assert q("SELECT status FROM label_entries", client.db_path)[0]["status"] == "active"

    # 3) has_solution 通过但展签复核超时：改动仍整体回滚，结论不误撤
    monkeypatch.setattr(logic, "has_solution", lambda *_a, **_kw: True)
    real_analyze = logic.analyze_pair

    def fake_analyze(blocks, obs, ia, ib):
        raise logic.SearchBudgetExceeded()
    monkeypatch.setattr(logic, "analyze_pair", fake_analyze)
    r = observe(client, 2, 2, "红")
    body = r.get_json()
    assert body["ok"] is False and "校验未完成" in body["msg"]
    assert len(q("SELECT * FROM observations", client.db_path)) == 1
    assert q("SELECT status FROM label_entries", client.db_path)[0]["status"] == "active"
    monkeypatch.setattr(logic, "analyze_pair", real_analyze)

