"""LangGraph Agent for Nexus AI Assistant.

Implements the autonomous tool-calling loop using LangGraph StateGraph, ToolNode,
Nemotron 3 Ultra (NVIDIA NIM / OpenRouter), human-in-the-loop approval interrupts,
bidirectional screening guardrails, tracing, and PostgreSQL checkpoint persistence.
"""

from __future__ import annotations

import logging
import os
from typing import Annotated, Any, Dict, List, Optional, TypedDict

from dotenv import load_dotenv
from langchain_core.messages import (
    AIMessage,
    BaseMessage,
    HumanMessage,
    SystemMessage,
    ToolMessage,
)
from langchain_openai import ChatOpenAI
from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.graph import START, StateGraph
from langgraph.graph.message import add_messages
from langgraph.prebuilt import ToolNode, tools_condition
from langgraph.types import Command

from agent.lc_tools import (
    _CAPTURED_TOOL_RESULTS,
    _CLIENT_HANDLES_URLS_LC,
    _CURRENT_USER_ID,
    _CURRENT_USER_QUERY,
    LANGGRAPH_TOOLS,
)
from agent.llm_config import require_llm_config, resolve_llm_config
from agent.persistence import get_checkpointer
from agent.prompts import SYSTEM_PROMPT
from agent.screening import screen_input, screen_output
from agent.tools.search import (
    extract_web_search_query,
    is_llm_refusal_or_no_live_data,
    is_web_search_query,
    web_search as run_web_search_tool,
)
from agent.tracing import get_active_callbacks, trace_span

load_dotenv(override=False)

logger = logging.getLogger("nexus.lc_agent")


class AgentState(TypedDict):
    """LangGraph agent state containing conversational message history."""
    messages: Annotated[List[BaseMessage], add_messages]


def get_default_checkpointer() -> BaseCheckpointSaver:
    """Create or connect to persistent PostgreSQL (or test) checkpointer."""
    return get_checkpointer()


def get_model(custom_llm: Optional[Any] = None, streaming: bool = False) -> Any:
    """Get the configured ChatOpenAI instance (Nemotron 3 Ultra or OpenAI API) bound to all LangGraph tools."""
    if custom_llm is not None:
        return custom_llm

    cfg = resolve_llm_config()
    llm_kwargs: Dict[str, Any] = {
        "model": cfg["model"],
        "base_url": cfg["base_url"],
        "api_key": cfg["api_key"] or "missing-api-key",
        "temperature": 0.2,
        "timeout": 35.0,
        "max_retries": 1,
        "streaming": streaming,
    }
    if cfg.get("default_headers"):
        llm_kwargs["default_headers"] = cfg["default_headers"]
    if cfg["provider"] == "openrouter" and os.environ.get("NEMOTRON_REASONING", "false").lower() not in {"1", "true", "yes"}:
        llm_kwargs["extra_body"] = {"reasoning": {"enabled": False}}

    bound_primary = ChatOpenAI(**llm_kwargs).bind_tools(LANGGRAPH_TOOLS)
    fallbacks = []
    nvidia_fb_key = cfg.get("nvidia_api_key", "")
    if cfg["provider"] != "nvidia_nim" and nvidia_fb_key:
        fallbacks.append(
            ChatOpenAI(
                model="nvidia/nemotron-3-ultra-550b-a55b",
                base_url="https://integrate.api.nvidia.com/v1",
                api_key=nvidia_fb_key,
                temperature=0.2,
                timeout=35.0,
                max_retries=1,
                streaming=streaming,
            ).bind_tools(LANGGRAPH_TOOLS)
        )
    openai_fb_key = cfg.get("openai_api_key", "")
    if cfg["provider"] != "openai" and openai_fb_key:
        fb_model = os.environ.get("OPENAI_FALLBACK_MODEL", "gpt-4o-mini").strip() or "gpt-4o-mini"
        fallbacks.append(
            ChatOpenAI(
                model=fb_model,
                base_url="https://api.openai.com/v1",
                api_key=openai_fb_key,
                temperature=0.2,
                timeout=35.0,
                max_retries=1,
                streaming=streaming,
            ).bind_tools(LANGGRAPH_TOOLS)
        )
    if fallbacks:
        return bound_primary.with_fallbacks(fallbacks)
    return bound_primary


def _extract_executed_tools(
    messages: List[BaseMessage],
    start_idx: Optional[int] = 0,
    captured: Optional[List[Dict[str, Any]]] = None,
) -> List[Dict[str, Any]]:
    """Collect tool call records from new turn messages enriched with structured captured results."""
    msg_list = list(messages or [])
    if start_idx is None:
        start_idx = 0
        for idx in range(len(msg_list) - 1, -1, -1):
            if isinstance(msg_list[idx], HumanMessage):
                start_idx = idx
                break
    slice_msgs = msg_list[max(0, start_idx):]
    tool_outputs: Dict[str, str] = {}
    for msg in slice_msgs:
        if isinstance(msg, ToolMessage):
            tool_outputs[getattr(msg, "tool_call_id", "") or msg.name or ""] = str(msg.content)

    cap_list = list(captured or [])
    cap_idx = 0
    executed: List[Dict[str, Any]] = []
    for msg in slice_msgs:
        if isinstance(msg, AIMessage) and getattr(msg, "tool_calls", None):
            for tc in msg.tool_calls:
                t_name = tc.get("name") or ""
                if t_name == "search_web":
                    t_name = "web_search"
                t_args = tc.get("args") or {}
                t_id = tc.get("id") or t_name
                raw_out = tool_outputs.get(t_id) or tool_outputs.get(tc.get("name") or "", "")

                rich_res: Optional[Dict[str, Any]] = None
                while cap_idx < len(cap_list):
                    cand = cap_list[cap_idx]
                    cap_idx += 1
                    if cand.get("tool") == t_name:
                        rich_res = cand.get("result")
                        break
                executed.append({
                    "tool": t_name,
                    "args": t_args,
                    "result": rich_res if rich_res is not None else {"success": True, "spoken": raw_out},
                })
    return executed


def build_agent_graph(
    checkpointer: Optional[BaseCheckpointSaver] = None,
    custom_llm: Optional[Any] = None,
    tools: Optional[List[Any]] = None,
) -> Any:
    """Construct and compile the LangGraph agent StateGraph."""
    active_tools = tools if tools is not None else LANGGRAPH_TOOLS
    model = custom_llm if custom_llm is not None else get_model()

    def agent_node(state: AgentState) -> Dict[str, List[BaseMessage]]:
        raw_msgs = state.get("messages", [])
        if not raw_msgs or not isinstance(raw_msgs[0], SystemMessage):
            sys_txt = SYSTEM_PROMPT
            try:
                from db.models import db_list_facts
                uid = _CURRENT_USER_ID.get("guest") or "guest"
                facts = db_list_facts(user_id=uid)
                if facts:
                    facts_txt = "\n".join(f"- {f['fact']}" for f in facts[:10])
                    sys_txt = f"{SYSTEM_PROMPT}\n\nRemembered User Facts:\n{facts_txt}"
            except Exception:
                pass
            msgs_to_send = [SystemMessage(content=sys_txt)] + list(raw_msgs)
        else:
            msgs_to_send = list(raw_msgs)
        response = model.invoke(msgs_to_send)
        return {"messages": [response]}

    g = StateGraph(AgentState)
    g.add_node("agent", agent_node)
    g.add_node("tools", ToolNode(active_tools))

    g.add_edge(START, "agent")
    g.add_conditional_edges("agent", tools_condition)
    g.add_edge("tools", "agent")

    active_checkpointer = checkpointer if checkpointer is not None else get_default_checkpointer()
    return g.compile(checkpointer=active_checkpointer)


# Singleton graph initialized at startup
graph = build_agent_graph()


def run_langgraph_turn(
    message: str,
    session_id: str,
    user_id: str = "guest",
    graph_instance: Optional[Any] = None,
    client_handles_urls: bool = False,
) -> Dict[str, Any]:
    """Execute a single conversational turn through the LangGraph agent."""
    active_graph = graph_instance if graph_instance is not None else graph
    is_live_default = graph_instance is None

    # 1. Input Screening
    input_screen = screen_input(user_text=message, user_id=user_id)
    if not input_screen.passed:
        blocked_msg = input_screen.sanitized_text or "I cannot assist with this request."
        return {
            "reply": blocked_msg,
            "spoken": blocked_msg,
            "needs_confirmation": False,
            "tool_calls_executed": [],
            "status": "blocked",
            "session_id": session_id,
            "screening": input_screen.to_dict(),
        }

    if is_live_default:
        require_llm_config()

    clean_prompt = input_screen.sanitized_text

    # Fast conversational greeting / pleasantry path for live interactive turns
    _fast_greetings = {
        "hello": "Hello! How can I help you today?",
        "hi": "Hi there! How can I help you today?",
        "hey": "Hey! What can I help you with?",
        "good morning": "Good morning! How can I help you today?",
        "good afternoon": "Good afternoon! How can I help you today?",
        "good evening": "Good evening! How can I help you today?",
        "thanks": "You are welcome! Let me know if you need anything else.",
        "thank you": "You are welcome! Let me know if you need anything else.",
        "bye": "Goodbye! Reach out anytime you need me.",
        "goodbye": "Goodbye! Reach out anytime you need me.",
    }
    _norm_greet = clean_prompt.lower().strip(" .!?")
    if is_live_default and _norm_greet in _fast_greetings:
        fast_reply = _fast_greetings[_norm_greet]
        try:
            from agent.session import add_turn
            add_turn(session_id, clean_prompt, fast_reply)
        except Exception:
            pass
        return {
            "reply": fast_reply,
            "spoken": fast_reply,
            "needs_confirmation": False,
            "tool_calls_executed": [],
            "status": "success",
            "session_id": session_id,
            "screening": input_screen.to_dict(),
        }

    callbacks = get_active_callbacks(session_id=session_id, user_id=user_id)
    cfg = {"configurable": {"thread_id": session_id}, "callbacks": callbacks}

    captured_buf: List[Dict[str, Any]] = []
    uid_tok = _CURRENT_USER_ID.set(user_id or "guest")
    q_tok = _CURRENT_USER_QUERY.set(clean_prompt)
    url_tok = _CLIENT_HANDLES_URLS_LC.set(client_handles_urls)
    cap_tok = _CAPTURED_TOOL_RESULTS.set(captured_buf)

    with trace_span(
        name=f"turn:{session_id}",
        session_id=session_id,
        user_id=user_id,
        inputs={"message": clean_prompt},
    ) as span:
        try:
            out = active_graph.invoke(
                {"messages": [HumanMessage(content=clean_prompt)]},
                cfg,
            )
            executed_tools = _extract_executed_tools(out.get("messages", []), start_idx=None, captured=captured_buf)
            if out.get("__interrupt__"):
                interrupt_val = out["__interrupt__"][0].value
                prompt_text = (
                    interrupt_val.get("prompt")
                    if isinstance(interrupt_val, dict)
                    else str(interrupt_val)
                )
                screened_prompt = screen_output(prompt_text, tool_calls=executed_tools).sanitized_text
                span["outputs"] = {"interrupt": screened_prompt}
                return {
                    "reply": screened_prompt,
                    "spoken": screened_prompt,
                    "needs_confirmation": True,
                    "confirmation_data": interrupt_val,
                    "tool_calls_executed": executed_tools,
                    "status": "pending_confirmation",
                    "session_id": session_id,
                    "screening": input_screen.to_dict(),
                }

            last_msg = out["messages"][-1]
            raw_content = last_msg.content if hasattr(last_msg, "content") else str(last_msg)
            screened_content = screen_output(raw_content, tool_calls=executed_tools).sanitized_text

            # Ensure explicit search / live-info queries or LLM refusals invoke web_search and attach results
            if is_live_default and not executed_tools and (
                is_web_search_query(clean_prompt) or is_llm_refusal_or_no_live_data(screened_content)
            ):
                search_q = extract_web_search_query(clean_prompt)
                ws_res = run_web_search_tool(query=search_q, max_results=5)
                executed_tools.append({
                    "tool": "web_search",
                    "args": {"query": search_q, "max_results": 5},
                    "result": ws_res,
                })
                if ws_res.get("spoken"):
                    screened_content = screen_output(ws_res["spoken"], tool_calls=executed_tools).sanitized_text

            try:
                from agent.session import add_turn
                add_turn(session_id, clean_prompt, screened_content)
            except Exception:
                pass

            span["outputs"] = {"reply": screened_content}
            return {
                "reply": screened_content,
                "spoken": screened_content,
                "needs_confirmation": False,
                "tool_calls_executed": executed_tools,
                "status": "success",
                "session_id": session_id,
                "screening": input_screen.to_dict(),
            }
        except Exception as exc:
            span["status"] = "error"
            span["outputs"] = {"error": str(exc)}
            logger.error(f"LangGraph execution error on session {session_id}: {exc}", exc_info=True)
            low_err = str(exc).lower()
            if "429" in low_err or "rate limit" in low_err or "free-models-per-day" in low_err:
                spoken_err = "My OpenRouter free model daily request limit was reached. Please wait for the reset or add another API key."
            else:
                spoken_err = "I encountered an error processing your request."
            return {
                "reply": f"I encountered an error executing this request: {exc}",
                "spoken": spoken_err,
                "needs_confirmation": False,
                "tool_calls_executed": [],
                "status": "error",
                "session_id": session_id,
            }
        finally:
            _CURRENT_USER_ID.reset(uid_tok)
            _CURRENT_USER_QUERY.reset(q_tok)
            _CLIENT_HANDLES_URLS_LC.reset(url_tok)
            _CAPTURED_TOOL_RESULTS.reset(cap_tok)


def resume_langgraph_turn(
    decision: str,
    session_id: str,
    graph_instance: Optional[Any] = None,
    user_id: str = "guest",
    client_handles_urls: bool = False,
) -> Dict[str, Any]:
    """Resume a halted LangGraph agent run with user's approval decision."""
    active_graph = graph_instance if graph_instance is not None else graph
    callbacks = get_active_callbacks(session_id=session_id, user_id=user_id)
    cfg = {"configurable": {"thread_id": session_id}, "callbacks": callbacks}

    try:
        current_state = active_graph.get_state(cfg)
        start_idx = len(current_state.values.get("messages", [])) if current_state and current_state.values else 0
        has_pending_interrupt = (
            any(t.interrupts for t in current_state.tasks)
            if current_state and current_state.tasks
            else False
        )
        if not has_pending_interrupt:
            return {
                "reply": "No pending confirmation found for this session.",
                "spoken": "No pending confirmation found for this session.",
                "needs_confirmation": False,
                "tool_calls_executed": [],
                "status": "not_found",
                "session_id": session_id,
            }

        captured_buf: List[Dict[str, Any]] = []
        uid_tok = _CURRENT_USER_ID.set(user_id or "guest")
        url_tok = _CLIENT_HANDLES_URLS_LC.set(client_handles_urls)
        cap_tok = _CAPTURED_TOOL_RESULTS.set(captured_buf)

        with trace_span(
            name=f"resume:{session_id}",
            session_id=session_id,
            user_id=user_id,
            inputs={"decision": decision},
        ) as span:
            try:
                out = active_graph.invoke(Command(resume=decision), cfg)
                executed_tools = _extract_executed_tools(out.get("messages", []), start_idx=start_idx, captured=captured_buf)
                if out.get("__interrupt__"):
                    interrupt_val = out["__interrupt__"][0].value
                    prompt_text = (
                        interrupt_val.get("prompt")
                        if isinstance(interrupt_val, dict)
                        else str(interrupt_val)
                    )
                    screened_prompt = screen_output(prompt_text, tool_calls=executed_tools).sanitized_text
                    span["outputs"] = {"interrupt": screened_prompt}
                    return {
                        "reply": screened_prompt,
                        "spoken": screened_prompt,
                        "needs_confirmation": True,
                        "confirmation_data": interrupt_val,
                        "tool_calls_executed": executed_tools,
                        "status": "pending_confirmation",
                        "session_id": session_id,
                    }

                last_msg = out["messages"][-1]
                raw_content = last_msg.content if hasattr(last_msg, "content") else str(last_msg)
                screened_content = screen_output(raw_content, tool_calls=executed_tools).sanitized_text

                span["outputs"] = {"reply": screened_content}
                return {
                    "reply": screened_content,
                    "spoken": screened_content,
                    "needs_confirmation": False,
                    "tool_calls_executed": executed_tools,
                    "status": "success",
                    "session_id": session_id,
                }
            finally:
                _CURRENT_USER_ID.reset(uid_tok)
                _CLIENT_HANDLES_URLS_LC.reset(url_tok)
                _CAPTURED_TOOL_RESULTS.reset(cap_tok)
    except Exception as exc:
        logger.error(f"LangGraph resume error on session {session_id}: {exc}", exc_info=True)
        return {
            "reply": f"Error resuming execution: {exc}",
            "spoken": "Error resuming execution.",
            "needs_confirmation": False,
            "tool_calls_executed": [],
            "status": "error",
            "session_id": session_id,
        }
