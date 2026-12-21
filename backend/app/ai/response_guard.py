"""聊天层没有提交、改期、取消预约或审批协调的权限，业务成功回执只由确认接口生成。"""
import re

from langchain_core.messages import ToolMessage


# 拦截模型将草稿说成已执行的常见表述。状态查询、政策说明、条件假设和未来时不能一概替换。
_CLAIM = re.compile(
    r"(?<!未)(?<!没)(?<!没有)(?<!无法)(?<!不代表)(?<!并非)(?<!才算)(?<!修改)(?<!变更)(?<!为“)(?<!/)"
    r"(?<!是否)(?<!如)(?<!若)(?<!如果)(?<!假如)(?<!倘若)(?<!如您)(?<!如你)(?<!若您)(?<!若你)(?<!如果您)(?<!如果你)(?<!针对)(?<!当前)"
    r"(?:已(?:经)?(?:成功)?(?:为你|为您|帮你|帮您|替你|替您)"
    r"(?:成功)?(?:提交(?!预约的|申请的|报修|故障单|书面)|完成预约|预约(?:成功|了)?|预订(?:成功|了)?|订好|订到|取消(?:了)?|改期(?:成功|完成|了)?|改到|换成|更换(?:成功|完成|了)?|换机(?:成功|完成|了)?|审批通过)"
    r"|已(?:经)?(?:成功)?(?:提交(?!预约的|申请的|报修|故障单|书面)|完成预约|预约(?:成功|了)?(?!设备(?:故障|维修|异常)|时段|资源)|预订(?:成功|了)?|订好|订到|取消(?:了)?|改期(?:成功|完成|了)?|改到|换成|更换(?:成功|完成|了)?|换机(?:成功|完成|了)?|审批通过)"
    r"|(?:预约|预订|申请|取消|提交|改期|换机|协调申请)(?:申请|订单)?(?:已)?(?:提交|取消|办理|更换|批准)?成功"
    r"|(?:预约|预订|订单|申请|协调申请)(?:现)?已(?:经)?(?:成功)?(?:取消|完成|生效|通过|改期|换机))"
    r"(?!后|时|的|再|才|则|会|可以|可|前|或|与|和|规则|流程|政策|记录|状态|列表|情况|筛选|方案|草稿)"
)
_CLEAR = re.compile(r"已(?:经)?(?:为你|为您|帮你|帮您)?(?:成功)?清空|清空成功")
_FALLBACK = "本轮没有执行预约提交、改期、取消或协调申请。请核对待确认卡片，实际状态以「我的预约」为准。"
_CLEAR_HELP = "偏好尚未清空。如需清空，请在「偏好记忆」中点击「清空」并确认。"
_TASK_CLAIM = re.compile(
    r"已(?:经)?(?:成功)?(?:帮你|为你|为您)?(?:创建|设置|订阅|开启|取消|暂停|恢复|删除).{0,12}(?:任务|监控|订阅|提醒|候补)|"
    r"(?:任务|监控|订阅|提醒|候补)[#＃\d]*(?:已(?:经)?(?:创建|设置|开启|取消|暂停|恢复|删除)|成功)"
)


def safe_reply(text: str, messages: list, parse) -> str:
    """仅使用当前轮的后端工具结果。不要把用户粘贴的回执或历史消息作为授权。"""
    clear = False
    draft = None
    coord_draft = None
    task_result = None
    records = []
    for msg in reversed(messages):
        if msg.type == "human":
            break
        if not isinstance(msg, ToolMessage) or msg.status == "error":
            continue
        if msg.name not in {
            "manage_proactive_tasks",
            "get_my_reservation",
            "analyze_my_reservations",
            "manage_user_memory",
            "prepare_lab_reservation",
            "prepare_equipment_reservation",
            "prepare_cancel_reservation",
            "prepare_reschedule_reservation",
            "prepare_coordination_request",
            "update_active_reservation_draft",
        }:
            continue
        data = parse(msg.content)
        if msg.name == "manage_proactive_tasks" and isinstance(data, dict) and task_result is None:
            task_result = data.get("error") or data.get("message")
        if not isinstance(data, dict) or "error" in data:
            continue
        if msg.name == "manage_user_memory" and data.get("requiresMemoryClearConfirmation"):
            clear = True
        elif msg.name == "get_my_reservation":
            records.extend(data.get("list", []))
        elif msg.name == "analyze_my_reservations" and isinstance(data.get("reservation"), dict):
            records.append(data["reservation"])
        elif msg.name == "prepare_coordination_request" and coord_draft is None:
            coord_draft = data.get("coordinationDraft")
        elif draft is None:
            draft = data.get("reservationDraft") or data.get("cancellationDraft")

    plain = re.sub(r"[\s*_\x60~\u200b]+", "", text)
    if clear or _CLEAR.search(plain):
        return _CLEAR_HELP
    if _TASK_CLAIM.search(plain):
        return task_result or "本轮没有执行后台任务变更，请在「监控与提醒」中核对。"
    if not _CLAIM.search(plain):
        return text
    if coord_draft:
        return (
            f"已整理「{coord_draft.get('request_type_name', '资源协调申请')}」待确认资料，尚未提交。"
            "请核对下方卡片并点击「确认提交协调申请」，提交后仍需等待管理员审核处理。"
        )
    if draft and draft.get("items"):
        return f"已整理 {len(draft['items'])} 笔待确认申请，尚未提交。请核对全部明细后确认整组。"
    if draft and isinstance(draft.get("reschedule_from"), dict):
        rf = draft["reschedule_from"]
        return (
            f"已整理预约 #{rf.get('reservation_id')} 的改期待确认资料，尚未取消原预约或提交新申请。"
            f"请核对新方案 {draft.get('lab_name')} {draft.get('date')} "
            f"{draft.get('start_time')}–{draft.get('end_time')} 后点击「确认改期并提交」。"
        )
    if draft:
        action = "取消预约" if draft.get("reservation_id") else "提交"
        return (
            f"已整理待确认资料，尚未执行操作。请核对 {draft.get('lab_name')} "
            f"{draft.get('date')} {draft.get('start_time')}–{draft.get('end_time')}，"
            f"点击「确认{action}」。"
        )
    if records:
        return "本轮仅查询了预约记录。\n" + "\n".join(
            f"- #{r['id']} {r['lab_name']} {r.get('equipment_name') or ''} "
            f"{r['date']} {r['start_time']}–{r['end_time']}，{r['status_name']}"
            for r in records
        )
    return _FALLBACK


def risky_sentence(text: str) -> bool:
    plain = re.sub(r"[\s*_\x60~\u200b]+", "", text)
    return bool(_CLAIM.search(plain) or _CLEAR.search(plain) or _TASK_CLAIM.search(plain))
