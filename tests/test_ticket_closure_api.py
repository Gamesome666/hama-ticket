"""关单链路的接口契约：解决说明必须能落地，闭环判定要给中文 label。"""
from __future__ import annotations


def test_patch_accepts_resolution_note(client, cs_headers):
    created = client.post(
        "/api/tickets",
        headers=cs_headers,
        json={
            "title": "关单接口契约：拍照搜题闪退",
            "content": "一进拍照搜题就闪退，版本 5.5.0。",
            "device_model": "hm_pad_x2",
            "app_version": "5.5.0",
        },
    )
    assert created.status_code == 200, created.text
    no = created.json()["ticket_no"]

    # 前端关单弹窗提交的是 resolution_note，必须与 resolution 等价
    patched = client.patch(
        f"/api/tickets/{no}",
        headers=cs_headers,
        json={"status": "closed", "resolution_note": "已指导升级到 5.4.0，复测正常"},
    )
    assert patched.status_code == 200, patched.text
    detail = patched.json()
    assert detail["status"] == "closed"
    assert detail["resolution"] == "已指导升级到 5.4.0，复测正常"

    ai = detail["ai"]
    assert "verdict" in ai and "verdict_label" in ai and "verdict_next" in ai
    assert ai["verdict"] in {"", "resolved", "unresolved", "unknown"}
