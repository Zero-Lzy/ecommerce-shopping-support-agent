"""Run requests from a workflow, feed tool observations back, and enforce stop rules."""

STOP_STATES = {
    "clarify": ("WAITING_FOR_USER", "missing_information"),
    "recommend": ("COMPLETED", "recommendation_ready"),
    "no_match": ("COMPLETED", "no_match"),
    "invalid_input": ("STOPPED", "invalid_input"),
    "unavailable": ("STOPPED", "tool_error"),
}


def run_loop(workflow, execute, *, max_calls):
    """Drive a workflow that yields (state, tool, arguments) and receives observations."""
    if type(max_calls) is not int or max_calls < 0:
        raise ValueError("工具调用预算须为非负整数")
    calls, steps = [], []
    observation = None
    previous_request = None
    previous_result = None
    same_observations = 0

    while True:
        try:
            state, tool, arguments = workflow.send(observation)
        except StopIteration as done:
            outcome = done.value
            final_state, reason = STOP_STATES[outcome["action"]]
            break

        request = (state, tool, arguments)
        if len(calls) >= max_calls:
            reason = "call_budget_exhausted"
            reply = "本轮查询次数已达上限，暂无法确认推荐。"
        elif request == previous_request and same_observations >= 3:
            reason = "repeated_no_progress"
            reply = "重复查询未获得新证据，已暂停查询。"
        else:
            observation = execute(tool, arguments, len(calls) + 1)
            calls.append(observation)
            steps.append({"state": state, "call_id": observation["call_id"], "status": observation["status"],
                          "remaining_calls": max_calls - len(calls)})
            result = (observation["status"], observation["result"])
            if request == previous_request and result == previous_result:
                same_observations += 1
            else:
                same_observations = 1
            previous_request, previous_result = request, result
            continue

        workflow.close()
        outcome = {"action": "unavailable", "reply": reply, "eligible": []}
        final_state = "STOPPED"
        break

    steps.append({"state": final_state, "reason": reason, "remaining_calls": max_calls - len(calls)})
    return {**outcome, "state": final_state, "stop_reason": reason, "state_trace": steps, "calls": calls}
