"""研究助手测试专用的模型替身。工具 ID、文件版本和证据必须由实际后端返回。"""

import json
from copy import deepcopy
from uuid import uuid4


def tool(name, **args):
    return {"tool_calls":[{"id": "call_" + uuid4().hex, "type":"function",
            "function":{"name":name,"arguments":json.dumps(args,ensure_ascii=False)}}]}


class DemoModel:
    def __init__(self, keyword="cedar", title="植物生长研究", outline=False, skip_preview=False):
        self.keyword, self.title = keyword, title
        self.outline, self.skip_preview = outline, skip_preview
        self.calls = []
        self.bad_evidence = False

    def __call__(self, url, key, payload):
        # Agent 在下一步会往同一消息列表追加内容，测试保存本次发出时的快照。
        self.calls.append(deepcopy(payload))
        messages = payload["messages"]
        if payload.get("response_format"):
            if "updates" in messages[0]["content"]:
                obj = {"updates":[{"slide_id":"method", "title":"研究方法与关键步骤"}]}
            else:
                eid = json.loads(messages[1]["content"].split("\n可引用证据\n")[-1])[0]["evidence_id"]
                if self.bad_evidence:
                    eid = "ev_invented"
                obj = {"title":self.title, "slides":[
                    {"slide_id":"cover","template":"cover","title":self.title, "lead":"论文研读与组会分享"},
                    {"slide_id":"method","template":"flowchart","title":"研究方法","evidence_ids":[eid],
                     "flow":{"nodes":[{"node_id":"a","label":"研究对象"},{"node_id":"b","label":"分析方法"}],
                             "edges":[{"source":"a","target":"b"}]}}]}
            return {"content":json.dumps(obj,ensure_ascii=False)}
        names = {t["function"]["name"] for t in payload["tools"]}
        if names == {"list_papers","inspect_paper"}:
            return tool("inspect_paper")
        if names == {"search_paper","read_paper","search_library","list_papers"}:
            return tool("search_paper",question=self.keyword)
        if names == {"plan_presentation"}:
            return tool("plan_presentation",objective="根据已检索的证据编写大纲")
        child = len(payload["tools"]) == 5
        results = {}
        for i, msg in enumerate(messages):
            if msg["role"] == "tool":
                name = messages[i-1]["tool_calls"][0]["function"]["name"]
                results[name] = json.loads(msg["content"])
        if child:
            if "inspect_paper" not in results:
                return tool("inspect_paper")
            if "search_paper" not in results:
                return tool("search_paper",question=self.keyword)
            if "read_paper" not in results:
                hit = results["search_paper"]["results"][0]
                return tool("read_paper",chunk_id=hit["chunk_id"])
            return {"content":"演示包括研究主题和方法。"}
        if "list_artifacts" not in results:
            return tool("list_artifacts")
        files = results["list_artifacts"]["files"]
        source = next((f["artifact_id"] for f in files if f["kind"]=="plan"), None)
        if source and "read_artifact" not in results:
            return tool("read_artifact",artifact_id=source)
        if "plan_presentation" not in results:
            return tool("plan_presentation", objective="设计两页汇报", source_artifact_id=source)
        if self.outline:
            return {"content":"大纲已生成，等待确认。"}
        if "render_presentation" not in results:
            return tool("render_presentation",plan_artifact_id=results["plan_presentation"]["plan_artifact_id"])
        if "preview_presentation" not in results and not self.skip_preview:
            return tool("preview_presentation",html_artifact_id=results["render_presentation"]["html_artifact_id"])
        return {"content":"已生成两页组会演示。第二页附有论文证据 [1]。"}
