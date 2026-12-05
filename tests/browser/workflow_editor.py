"""Real browser smoke test; uses an isolated DB and no Agent CLI."""
import json
import os
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
from contextlib import closing
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs
from urllib.request import urlopen

from playwright.sync_api import expect, sync_playwright


def advance_to_approval(database):
    from orchestrator.storage import store

    with patch.object(store, "DB", database):
        execution_id = store.claim()["id"]
        upstream = store.claim_next_task(execution_id)
        store.complete_task_run(execution_id, upstream["id"], "测试草案")
        approval = store.claim_next_task(execution_id)
        store.pause_approval(execution_id, approval["id"])


def run_test():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        workspace = root / "skill source"
        descriptions = {
            "collect-docs": "Collect source documents for review.",
            "write-docs": "Write structured documentation from collected evidence.",
        }
        for skill, description in descriptions.items():
            target = workspace / ".trae" / "skills" / skill
            target.mkdir(parents=True)
            (target / "SKILL.md").write_text(
                f"---\ndescription: {description}\n---\n\n# Test Skill\n",
                encoding="utf-8",
            )
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        url = f"http://127.0.0.1:{port}"
        (root / "kestra-lite.toml").write_text(
            f'[storage]\nroot = "data"\n[web]\nbase_url = "{url}"\n', encoding="utf-8"
        )
        env = {**os.environ, "HOME": str(workspace), "USERPROFILE": str(workspace)}
        server = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "orchestrator.api.web:app",
             "--host", "127.0.0.1", "--port", str(port)],
            env=env, cwd=root,
        )
        try:
            for _ in range(100):
                if server.poll() is not None:
                    raise RuntimeError("Web server exited before startup")
                try:
                    with urlopen(url + "/workflows", timeout=1):
                        break
                except OSError:
                    time.sleep(0.1)
            else:
                raise RuntimeError("Web server did not start")
            with sync_playwright() as playwright:
                browser = playwright.chromium.launch()
                page = browser.new_page(viewport={"width": 1440, "height": 900})
                errors = []
                page.on("pageerror", lambda error: errors.append(str(error)))
                page.goto(url + "/")
                expect(page.get_by_role("link", name="运行 Skill")).to_have_count(0)
                page.goto(url + "/workflows")
                expect(page.locator("#workflow-builder")).to_have_count(0)
                expect(page.locator(".execution-list")).to_be_visible()
                create = page.locator(".top-actions").get_by_role("link", name="创建 Workflow")
                expect(create).to_be_visible()
                create.click()
                expect(page.locator("#workflow-builder")).to_be_visible()
                expect(page.locator(".execution-list")).to_have_count(0)
                expect(page.locator(".top-actions").get_by_role("button", name="保存")).to_be_visible()
                page.locator(".top-actions").get_by_role("link", name="取消").click()
                expect(page).to_have_url(url + "/workflows")
                expect(page.locator("#workflow-builder")).to_have_count(0)
                create.click()
                expect(page.locator("#workflow-builder")).to_be_visible()
                expect(page.locator("#builder-validation")).to_be_hidden()
                expect(page.locator("#workflow-builder")).not_to_contain_text("只读预览")
                expect(page.locator("#workflow-builder")).not_to_contain_text("可视化定义 · 最多 20 个 Task")
                expect(page.get_by_label("Skill 来源目录")).to_have_count(0)
                expect(page.get_by_role("button", name="刷新 Skill 列表")).to_have_count(0)
                workflow_name = "模块设计文档 · 审批测试 & + 中文"
                page.locator("#workflow-name").fill(workflow_name)
                expect(page.locator("#builder-validation")).to_be_hidden()
                page.locator("#builder-save").click()
                expect(page.locator("#builder-validation")).to_contain_text("请至少添加一个任务。")
                page.locator("#builder-add-skill").click()
                page.locator("#task-1-name").fill("收集资料")
                page.locator("#task-1-skill").select_option("collect-docs")
                expect(page.locator("#task-1-skill option[value=collect-docs]")).to_have_text(
                    "collect-docs — Collect source documents for review."
                )
                expect(page.locator("#task-1-skill-description")).to_contain_text(
                    "Collect source documents for review."
                )
                page.locator("#task-1-skill").select_option("write-docs")
                expect(page.locator("#task-1-skill-description")).to_contain_text(
                    "Write structured documentation from collected evidence."
                )
                page.locator("#task-1-skill").select_option("collect-docs")
                page.locator("#task-1-prompt").fill("收集")
                page.locator("#task-1-outputs").fill("*.xlsx\nreports/*.pdf")
                # Layout regression: full-width builder, aligned single-line inputs,
                # desktop side-by-side topology and narrow-screen stacking.
                for width in (1440, 1086, 390):
                    page.set_viewport_size({"width": width, "height": 900})
                    boxes = page.evaluate("""() => {
                        const rect = id => document.querySelector(id).getBoundingClientRect();
                        const builder = rect("#workflow-builder"), heading = rect(".page-heading");
                        const editor = rect(".builder-editor"), topology = rect(".builder-topology");
                        const name = rect("#workflow-name");
                        const graph = document.querySelector("#builder-graph");
                        return {builder: builder.width, list: heading.width,
                                editorRight: editor.right, editorTop: editor.top, editorBottom: editor.bottom,
                                topologyLeft: topology.left, topologyTop: topology.top,
                                nameHeight: name.height,

                                graphWidth: graph.clientWidth, graphScroll: graph.scrollWidth,
                                documentWidth: document.documentElement.scrollWidth};
                    }""")
                    assert abs(boxes["builder"] - boxes["list"]) <= 2, (width, boxes)
                    assert boxes["nameHeight"] < 48, (width, boxes)
                    assert boxes["documentWidth"] <= width + 1, (width, boxes)
                    if width >= 1086:
                        assert boxes["topologyLeft"] >= boxes["editorRight"], (width, boxes)
                        assert boxes["graphScroll"] <= boxes["graphWidth"] + 1, (width, boxes)
                    else:
                        # Topology sits below the form instead of squeezing both columns.
                        assert boxes["topologyTop"] >= boxes["editorBottom"] - 1, (width, boxes)
                page.set_viewport_size({"width": 1440, "height": 900})
                page.locator("#builder-add-approval").click()
                page.locator("#task-2-name").fill("审核")
                page.locator("#builder-add-skill").click()
                page.locator("#task-3-name").fill("写作")
                page.locator("#task-3-skill").select_option("write-docs")
                page.locator("#task-3-prompt").fill("写作")
                page.locator("#task-3-timeout").fill("60")
                expect(page.locator("#builder-save")).to_be_enabled()
                expect(page.locator("#builder-graph .graph-node")).to_have_count(3)
                expect(page.locator("#builder-graph .graph-edge")).to_have_count(2)
                expect(page.get_by_role("button", name="删除 task-1")).to_be_disabled()
                # Reordering never changes IDs or dependencies.
                page.get_by_role("button", name="上移 task-3").click()
                definition = json.loads(page.locator("#workflow-tasks").input_value())
                assert [task["id"] for task in definition] == ["task-1", "task-3", "task-2"]
                assert definition[1]["depends_on"] == ["task-2"]
                # Adding a back edge must prevent submission and topology generation.
                page.locator(".builder-card").filter(has=page.locator("#task-1-name")).get_by_label("写作 (task-3)", exact=True).check()
                expect(page.locator("#builder-graph")).to_contain_text("循环")
                page.locator("#builder-save").click()
                expect(page.locator("#builder-validation")).to_contain_text("循环")
                page.locator(".builder-card").filter(has=page.locator("#task-1-name")).get_by_label("写作 (task-3)", exact=True).uncheck()
                expect(page.locator("#builder-validation")).to_be_hidden()
                expect(page.locator("#builder-save")).to_be_enabled()
                page.locator("#task-3-name").fill("  ")
                assert json.loads(page.locator("#workflow-tasks").input_value())[1]["name"] == "write-docs"
                page.locator("#task-3-name").fill("收集资料")
                expect(page.locator(".builder-card").filter(has=page.locator("#task-2-name")).locator("#task-2-dependency option[value=task-3]")).to_have_text("收集资料 (task-3)")
                page.locator("#task-3-name").fill("写作")
                # A failed server response must keep the form intact and lock editing while in flight.
                pending = []
                def reject(route):
                    if route.request.method == "POST":
                        pending.append(route)
                    else:
                        route.continue_()
                page.route("**/workflows", reject)
                page.locator("#builder-save").click()
                expect(page.locator("#task-3-prompt")).to_be_disabled()
                expect(page.locator("#builder-add-skill")).to_be_disabled()
                # Wait for the intercepted POST before completing it.
                for _ in range(50):
                    if pending:
                        break
                    page.wait_for_timeout(100)
                assert pending, "POST was not intercepted"
                pending[0].fulfill(status=422, content_type="application/json",
                                   body=json.dumps({"detail": "validation smoke test"}))
                expect(page.locator("#builder-error")).to_contain_text("validation smoke test")
                expect(page.locator("#task-3-prompt")).to_be_enabled()
                expect(page.locator("#task-3-prompt")).to_have_value("写作")
                page.unroute("**/workflows", reject)
                with page.expect_request(lambda request: request.method == "POST" and request.url.endswith("/workflows")) as submitted:
                    page.locator("#builder-save").click()
                request = submitted.value
                assert request.headers["content-type"].lower() == "application/x-www-form-urlencoded;charset=utf-8"
                fields = parse_qs(request.post_data or "", encoding="utf-8", errors="strict")
                assert fields["name"] == [workflow_name], fields
                assert "source_workspace" not in fields
                definition = json.loads(fields["tasks_json"][0])
                assert definition[0]["name"] == "收集资料"
                assert definition[0]["prompt"] == "收集"
                row = page.get_by_role("row").filter(has_text=workflow_name)
                expect(row).to_be_visible()
                expect(page.locator("#workflow-builder")).to_have_count(0)
                # A page reload proves the displayed name is read from persistence,
                # not a temporary client-side value.
                page.reload()
                expect(row).to_be_visible()
                with closing(sqlite3.connect(root / "data" / "workbench.sqlite3")) as db:
                    saved_name, saved_json = db.execute("SELECT name, definition_json FROM workflows WHERE name = ?", (workflow_name,)).fetchone()
                    assert saved_name == workflow_name
                    assert "source_workspace" not in json.loads(saved_json)
                    saved_tasks = json.loads(saved_json)["tasks"]
                    assert saved_tasks[0]["name"] == "收集资料"
                    assert saved_tasks[0]["prompt"] == "收集"
                    assert saved_tasks[1]["prompt"] == "写作"
                expect(row.get_by_role("textbox")).to_have_count(0)
                expect(row.get_by_role("combobox")).to_have_count(0)
                with page.expect_response(lambda response: "/executions/" in response.url and response.request.method == "GET" and response.request.is_navigation_request()) as navigation:
                    row.get_by_role("button", name="运行").click()
                assert navigation.value.status == 200
                expect(page).to_have_url(__import__("re").compile(r"/executions/\d+\?tab=flow$"))
                expect(page.locator("#execution-title")).to_contain_text(workflow_name)
                expect(page.locator("#execution-flow")).to_be_visible()
                expect(page.locator("#overview-approval-hint")).to_be_hidden()
                skill_node = page.locator(".flow-node").filter(has=page.locator(".flow-node-name", has_text="收集资料"))
                expect(skill_node.locator(".flow-node-heading > .flow-node-kind")).to_have_text("Skill")
                expect(skill_node.locator(".flow-node-meta")).to_have_count(0)
                approval_node = page.locator(".flow-node").filter(has=page.locator(".flow-node-name", has_text="审核"))
                expect(approval_node.locator(".flow-node-heading > .flow-node-kind")).to_have_text("人工确认")
                expect(approval_node.locator(".flow-dependencies")).to_be_visible()
                positions = skill_node.locator(".flow-node-heading > *").evaluate_all(
                    "(nodes) => nodes.map(node => { const r = node.getBoundingClientRect(); return [r.left, r.right, r.top, r.bottom]; })"
                )
                assert len(positions) == 2 and positions[1][0] >= positions[0][1] - 1, positions
                assert positions[0][2] < positions[1][3] and positions[1][2] < positions[0][3], positions
                with closing(sqlite3.connect(root / "data" / "workbench.sqlite3")) as db:
                    actual_workspace, managed = db.execute("SELECT workspace, managed_workspace FROM executions ORDER BY id DESC LIMIT 1").fetchone()
                    assert Path(actual_workspace).parent == root / "data" / "workspaces" and managed
                expect(page.locator("body")).not_to_contain_text(actual_workspace)
                expect(page.locator("body")).not_to_contain_text(str(workspace))
                feedback = page.get_by_label("确认意见 / 修改要求")
                revise = page.get_by_role("button", name="退回上游任务修改")
                validation = page.get_by_text("退回修改前，请填写具体的修改要求。", exact=True)
                database = root / "data" / "workbench.sqlite3"
                # The waiting state must update in place without a full page reload.
                page.evaluate("window.tabPollSentinel = true")
                advance_to_approval(database)
                expect(page.locator("#overview-approval-hint")).to_be_visible()
                expect(page.locator("#confirmation-form")).to_have_count(0)
                assert page.evaluate("window.tabPollSentinel") is True
                execution_url = page.url
                cancel_button = page.get_by_role("button", name="取消执行")
                cancel_dialog = page.locator("#cancel-execution-dialog")
                cancel_button.click()
                expect(cancel_dialog).to_be_visible()
                expect(cancel_dialog).to_contain_text("确定取消这次 Execution？")
                page.keyboard.press("Escape")
                expect(cancel_dialog).to_be_hidden()
                cancel_button.click()
                cancel_dialog.get_by_role("button", name="暂不取消").click()
                expect(cancel_dialog).to_be_hidden()
                for tab, panel in (("logs", "#stage-logs"), ("outputs", "#artifact-list")):
                    page.locator(f'a[href="?tab={tab}"]').click()
                    expect(page.locator(panel)).to_be_visible()
                    expect(page.locator("#execution-title")).to_contain_text(workflow_name)
                    expect(page.locator("#confirmation-form")).to_have_count(0)
                    expect(page.locator("#overview-approval-hint")).to_be_visible()
                    page.evaluate("window.tabPollSentinel = true")
                    # More than one polling cycle must succeed without reloading this tab.
                    for _ in range(2):
                        with page.expect_response(lambda response: "/snapshot?" in response.url):
                            pass
                    assert page.evaluate("window.tabPollSentinel") is True
                page.locator('a[href="?tab=overview"]').click()
                expect(page.locator("#execution-title")).to_contain_text(workflow_name)
                expect(feedback).to_be_visible()
                edited_name = workflow_name + " · 已编辑"
                page.goto(url + "/workflows")
                row.get_by_role("link", name="编辑", exact=True).click()
                expect(page.get_by_role("heading", name="编辑 Workflow")).to_be_visible()
                expect(page.locator("#workflow-name")).to_have_value(workflow_name)
                expect(page.locator("#task-1-prompt")).to_have_value("收集")
                expect(page.locator("#task-1-outputs")).to_have_value("*.xlsx\nreports/*.pdf")
                expect(page.locator("#task-2-dependency")).to_have_value("task-1")
                page.locator("#workflow-name").fill(edited_name)
                page.locator("#task-1-prompt").fill("")
                page.locator("#builder-save").click()
                expect(page).to_have_url(url + "/workflows")
                row = page.get_by_role("row").filter(has_text=edited_name)
                expect(row).to_be_visible()
                with closing(sqlite3.connect(database)) as db:
                    edited_definition, = db.execute(
                        "SELECT definition_json FROM workflows WHERE name = ?", (edited_name,)
                    ).fetchone()
                    assert json.loads(edited_definition)["tasks"][0]["prompt"] == ""
                page.goto(execution_url)
                page.locator('a[href="?tab=overview"]').click()
                expect(page.locator("#execution-title")).to_contain_text(workflow_name)
                expect(page.locator("#execution-title")).not_to_contain_text(edited_name)
                page.locator('a[href="?tab=flow"]').click()
                task_toggle = page.get_by_role("button", name="收集资料", exact=True)
                task_toggle.click()
                task_details = page.locator("#" + task_toggle.get_attribute("aria-controls"))
                input_fields = task_details.locator(".gantt-fields")
                expect(input_fields).to_be_visible()
                expect(input_fields).to_contain_text("收集")
                expect(task_details.locator(".gantt-output-text")).to_have_text("测试草案")
                page.goto(url + "/workflows")
                row.get_by_role("link", name="删除").click()
                expect(page.get_by_role("heading", name=f"删除 Workflow「{edited_name}」？")).to_be_visible()
                dialog = page.get_by_role("dialog")
                expect(dialog).to_be_visible()
                expect(page).to_have_url(url + "/workflows")
                dialog.get_by_role("button", name="取消").click()
                expect(dialog).to_be_hidden()
                row.get_by_role("link", name="删除").click()
                page.get_by_role("button", name="确认删除").click()
                expect(row).to_have_count(0)
                page.goto(execution_url)
                page.locator('a[href="?tab=overview"]').click()
                for empty in ("", "  \n "):
                    feedback.fill(empty)
                    revise.click()
                    expect(validation).to_be_visible()
                    expect(feedback).to_be_focused()
                feedback.fill("补充活动时间")
                expect(validation).to_be_hidden()
                revise.click()
                expect(feedback).to_have_count(0)
                advance_to_approval(database)
                expect(page.locator("#overview-approval-hint")).to_be_visible()
                page.locator('a[href="?tab=overview"]').click()
                revise.click()
                expect(validation).to_be_visible()
                page.get_by_role("button", name="确认并继续").click()
                expect(feedback).to_have_count(0)
                expect(page.locator("#overview-approval-hint")).to_be_hidden()
                expect(page.locator("#execution-flow")).to_be_visible()
                page.locator('a[href="?tab=overview"]').click()
                expect(page.locator("#execution-title")).to_contain_text(workflow_name)
                # Browser round trip for Skill-internal interaction, separate from Approval Task.
                from orchestrator.storage import store
                with patch.object(store, "DB", database), patch.object(store, "DATA", root / "data"):
                    previous_id = int(execution_url.split("?")[0].rsplit("/", 1)[-1])
                    store.request_cancel_execution(previous_id)
                    interactive_id = store.create_workflow("交互冒烟", [
                        {"id": "run", "skill": "collect-docs", "interactive": True},
                    ])
                    run_id = store.create_workflow_execution(interactive_id, str(workspace))
                    page.goto(f"{url}/executions/{run_id}?tab=flow")
                    expect(page.locator("#overview-approval-hint")).to_be_hidden()
                    execution = store.claim()
                    assert execution["id"] == run_id
                    task = store.claim_next_task(run_id)
                    draft = root / "01-collect.md"
                    draft.write_text("# 收集结果\n\n| 项目 | 状态 |\n| --- | --- |\n| 接口 | 完成 |\n\n1. 检查草稿", encoding="utf-8")
                    draft_id = store.add_artifact(run_id, task["id"], draft.name, draft, "text/markdown", draft.stat().st_size)
                    longer = root / "longer-artifact-filename-for-column-alignment.md"
                    longer.write_bytes(b"x" * 2048)
                    store.add_artifact(run_id, task["id"], longer.name, longer, "text/markdown", longer.stat().st_size)
                    store.pause_skill_interaction(run_id, task["id"], "browser-session", "第一轮问题", 1)
                    expect(page.locator("#overview-approval-hint")).to_be_visible()
                    page.locator('a[href="?tab=outputs"]').click()
                    rows = page.locator("#artifact-list .artifact-row")
                    expect(rows).to_have_count(2)
                    expect(rows.first.get_by_role("link", name="下载")).to_be_visible()
                    expect(rows.nth(1).get_by_role("link", name="下载")).to_be_visible()
                    expect(rows.nth(1).locator("small")).to_have_text("2 KB · 尝试 1")
                    with page.expect_response(lambda response: "/snapshot?" in response.url):
                        pass
                    expect(rows.nth(1).locator("small")).to_have_text("2 KB · 尝试 1")
                    preview = rows.first.get_by_role("button", name="预览")
                    preview.click()
                    list_item = page.locator("#artifact-list .markdown-preview ol li")
                    expect(list_item).to_have_css("display", "list-item")
                    with page.expect_response(lambda response: "/snapshot?" in response.url):
                        pass
                    expect(rows.first.get_by_role("button", name="收起")).to_be_focused()
                    for selector in ("small", ".artifact-actions"):
                        boxes = rows.locator(selector).evaluate_all(
                            "(nodes) => nodes.map(node => { const r = node.getBoundingClientRect(); return [r.left, r.right]; })"
                        )
                        assert abs(boxes[0][0] - boxes[1][0]) < 1, boxes
                        assert abs(boxes[0][1] - boxes[1][1]) < 1, boxes
                    page.locator('a[href="?tab=overview"]').click()
                    expect(page.get_by_role("heading", name="等待 Skill 回复")).to_be_visible()
                    expect(page.get_by_text("第一轮问题", exact=True)).to_be_visible()
                    first_request = page.locator('input[name="request_id"]').input_value()
                    page.get_by_label("回复 Skill").fill("修改草稿")
                    draft_row = page.locator(f'.pending-artifacts [data-artifact-id="{draft_id}"]').first
                    preview = draft_row.get_by_role("button", name="预览")
                    preview.click()
                    expect(draft_row.get_by_role("heading", name="收集结果")).to_be_visible()
                    expect(draft_row.locator(".markdown-preview table")).to_be_visible()
                    expect(draft_row.get_by_role("link", name="下载")).to_have_count(0)
                    with page.expect_response(lambda response: "/snapshot?" in response.url):
                        pass
                    expect(draft_row.get_by_role("heading", name="收集结果")).to_be_visible()
                    expect(page.get_by_label("回复 Skill")).to_have_value("修改草稿")
                    expect(draft_row.get_by_role("link", name="下载")).to_have_count(0)
                    draft_row.get_by_role("button", name="收起").click()
                    expect(draft_row.locator(".artifact-preview")).to_be_hidden()
                    draft_row.get_by_role("button", name="预览").click()
                    expect(draft_row.get_by_role("heading", name="收集结果")).to_be_visible()
                    page.get_by_role("button", name="提交回复并继续").click()
                    expect(page.locator("#skill-response")).to_have_count(0)
                    resumed = store.claim()
                    resumed_task = store.claim_next_task(run_id)
                    assert resumed_task["id"] == task["id"]
                    assert resumed_task["definition"]["interaction"]["reply"] == "修改草稿"
                    store.pause_skill_interaction(run_id, task["id"], "browser-session", "第二轮问题", 2)
                    expect(page.locator("#overview-approval-hint")).to_be_visible()
                    page.locator('a[href="?tab=overview"]').click()
                    expect(page.get_by_text("第二轮问题", exact=True)).to_be_visible()
                    assert page.locator('input[name="request_id"]').input_value() != first_request
                    page.get_by_label("回复 Skill").fill("确认")
                    page.get_by_role("button", name="提交回复并继续").click()
                    expect(page.locator("#overview-approval-hint")).to_be_hidden()
                    resumed = store.claim()
                    resumed_task = store.claim_next_task(run_id)
                    assert resumed_task["id"] == task["id"]
                    assert resumed_task["definition"]["interaction"]["reply"] == "确认"
                    store.complete_task_run(run_id, task["id"], "最终完成")
                    store.complete_execution(run_id, resumed["root_task_run_id"], "最终完成")
                    page.locator('a[href="?tab=overview"]').click()
                    expect(page.locator("#execution-status")).to_contain_text("成功")
                    expect(page.locator("#final-output")).to_have_text("最终完成")
                # Agent Task editor: discoverable checkbox picker, search, bulk select and clear.
                page.goto(url + "/workflows")
                agent_create = page.locator(".top-actions").get_by_role("link", name="创建 Workflow")
                agent_create.click()
                agent_workflow_name = "自主 Skill 编排"
                page.locator("#workflow-name").fill(agent_workflow_name)
                page.locator("#builder-add-agent").click()
                page.locator("#task-1-name").fill("Agent 分析")
                picker = page.locator("#task-1-skills")
                collect_checkbox = picker.locator('input[type="checkbox"][value="collect-docs"]')
                write_checkbox = picker.locator('input[type="checkbox"][value="write-docs"]')
                search = page.locator("#task-1-skills-search")
                search.fill("collect-docs")
                expect(collect_checkbox).to_be_visible()
                expect(write_checkbox).to_be_hidden()
                picker.locator(".agent-skill-select-all").click()
                expect(collect_checkbox).to_be_checked()
                search.fill("write-docs")
                expect(write_checkbox).to_be_visible()
                write_checkbox.check()
                expect(picker).to_contain_text("已选择 2 / 10")
                search.fill("")
                picker.locator(".agent-skill-clear").click()
                expect(picker).to_contain_text("已选择 0 / 10")
                picker.locator(".agent-skill-select-all").click()
                expect(collect_checkbox).to_be_checked()
                expect(write_checkbox).to_be_checked()
                expect(picker).to_contain_text("已选择 2 / 10")
                picker.locator('.agent-skill-remove[aria-label="移除 collect-docs"]').click()
                expect(collect_checkbox).not_to_be_checked()
                expect(picker).to_contain_text("已选择 1 / 10")
                collect_checkbox.check()
                expect(picker).to_contain_text("已选择 2 / 10")
                page.locator("#task-1-prompt").fill("依次调用两个 Skill 并生成架构报告。")
                page.locator("#task-1-outputs").fill("poc/*.md")
                expect(page.locator("#builder-save")).to_be_enabled()
                page.locator("#builder-save").click()
                agent_row = page.get_by_role("row").filter(has_text=agent_workflow_name)
                expect(agent_row).to_be_visible()
                with page.expect_response(lambda response: "/executions/" in response.url and response.request.method == "GET" and response.request.is_navigation_request()) as agent_navigation:
                    agent_row.get_by_role("button", name="运行").click()
                assert agent_navigation.value.status == 200
                expect(page.locator("#execution-flow")).to_be_visible()
                agent_node = page.locator(".flow-node").filter(
                    has=page.locator(".flow-node-name", has_text="Agent 分析")
                )
                expect(agent_node.locator(".flow-node-heading > .flow-node-kind")).to_have_text("Agent")
                assert not errors, errors
                browser.close()
        finally:
            server.terminate()
            try:
                server.wait(timeout=10)
            except subprocess.TimeoutExpired:
                server.kill()
                server.wait()


if __name__ == "__main__":
    run_test()
