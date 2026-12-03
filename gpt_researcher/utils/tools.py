"""
Tool-enabled LLM utilities for GPT Researcher

This module provides provider-agnostic tool calling functionality using LangChain's
unified interface. It allows any LLM provider that supports function calling to use
tools seamlessly.
"""

import asyncio
import logging
import json
import re
from typing import Any, Dict, List, Tuple, Callable, Optional
from langchain_core.messages import HumanMessage, SystemMessage, AIMessage
from langchain_core.tools import tool

from .costs import calculate_llm_cost
from .llm import create_chat_completion
from ..llm_provider.generic.base import NO_SUPPORT_TEMPERATURE_MODELS

logger = logging.getLogger(__name__)


def _track_response_cost(
    *,
    llm_provider: str | None,
    model: str | None,
    input_payload: Any,
    response_message: Any,
    request_options: Dict[str, Any],
    cost_callback: Callable | None,
) -> None:
    if not cost_callback:
        return

    response_content = getattr(response_message, "content", "") or ""
    llm_costs = calculate_llm_cost(
        llm_provider=llm_provider,
        model=model,
        input_content=str(input_payload),
        output_content=str(response_content),
        response_metadata=getattr(response_message, "response_metadata", None),
        usage_metadata=getattr(response_message, "usage_metadata", None),
        request_options=request_options,
    )
    cost_callback(llm_costs)


async def create_chat_completion_with_tools(
    messages: List[Dict[str, str]],
    tools: List[Callable],
    model: str | None = None,
    temperature: float | None = 0.4,
    max_tokens: int | None = 4000,
    llm_provider: str | None = None,
    llm_kwargs: Dict[str, Any] | None = None,
    cost_callback: Callable = None,
    websocket: Any | None = None,
    max_tool_rounds: int = 3,
    max_tool_calls: int = 8,
    tool_timeout: float = 30,
    model_timeout: float = 90,
    trace_context: Dict[str, Any] | None = None,
    allow_fallback: bool = True,
    **kwargs
) -> Tuple[str, List[Dict[str, Any]]]:
    """
    Create a chat completion with tool calling support across all LLM providers.
    
    This function uses LangChain's bind_tools() to enable function calling in a 
    provider-agnostic way. The AI decides autonomously when and how to use tools.
    
    Args:
        messages: List of chat messages with role and content
        tools: List of LangChain tool functions (decorated with @tool)
        model: The model to use (from config)
        temperature: Temperature for generation
        max_tokens: Maximum tokens to generate
        llm_provider: LLM provider name (from config)
        llm_kwargs: Additional LLM keyword arguments
        cost_callback: Callback function for cost tracking
        websocket: Optional websocket for streaming
        **kwargs: Additional arguments
        
    Returns:
        Tuple of (response_content, tool_calls_metadata)
        
    Raises:
        Exception: If tool-enabled completion fails, falls back to simple completion
    """
    try:
        from ..llm_provider.generic.base import GenericLLMProvider
        
        # Create LLM provider using the config
        provider_kwargs = {
            'model': model,
            'temperature': None if model in NO_SUPPORT_TEMPERATURE_MODELS else temperature,
            'max_tokens': max_tokens,
            **(llm_kwargs or {})
        }
        
        llm_provider_instance = GenericLLMProvider.from_provider(
            llm_provider, 
            **provider_kwargs
        )
        
        # Convert messages to LangChain format
        lc_messages = []
        for msg in messages:
            if msg["role"] == "system":
                lc_messages.append(SystemMessage(content=msg["content"]))
            elif msg["role"] == "user":
                lc_messages.append(HumanMessage(content=msg["content"]))
            elif msg["role"] == "assistant":
                lc_messages.append(AIMessage(content=msg["content"]))
        
        # Bind tools to the LLM - this works across all LangChain providers that support function calling
        llm_with_tools = llm_provider_instance.llm.bind_tools(tools)
        
        from langchain_core.messages import ToolMessage
        tool_calls_metadata = []
        max_tool_rounds = max(0, min(int(max_tool_rounds), 5))
        max_tool_calls = max(1, min(int(max_tool_calls), 20))
        executed = 0

        def emit(event, **fields):
            logger.info("chat_tool_trace %s", json.dumps({
                **(trace_context or {}), "event": event, **fields,
            }, ensure_ascii=False))

        async def invoke(runnable, stage):
            result = await asyncio.wait_for(runnable.ainvoke(lc_messages), timeout=model_timeout)
            _track_response_cost(
                llm_provider=llm_provider, model=model, input_payload=lc_messages,
                response_message=result, request_options=provider_kwargs, cost_callback=cost_callback,
            )
            emit(stage, tool_call_count=len(getattr(result, 'tool_calls', None) or []),
                 response_chars=len(result.content or ''),
                 finish_reason=(getattr(result, 'response_metadata', None) or {}).get('finish_reason'))
            return result

        async def final_answer(reason):
            emit('tool_loop.finalize', reason=reason, executed_tools=executed)
            lc_messages.append(HumanMessage(content=(
                "The tool phase is finished. Give the final substantive answer now using the report and "
                "the tool evidence already provided. Do not promise to search later or request more tools. "
                "If evidence is missing, clearly explain the limitation; do not invent details."
            )))
            # Unbound model: synthesis cannot start another tool round.
            response = await invoke(llm_provider_instance.llm, 'tool_loop.final_answer')
            if getattr(response, 'tool_calls', None):
                raise RuntimeError('Model requested tools during the final answer phase')
            return response.content, tool_calls_metadata

        for round_index in range(max_tool_rounds + 1):
            emit('tool_loop.round', model_turn=round_index + 1,
                 tool_round_budget=max_tool_rounds, executed_tools=executed)
            response = await invoke(llm_with_tools, 'tool_loop.model_response')
            calls = getattr(response, 'tool_calls', None) or []
            if not calls:
                # A short "I will search again" is an interim message, not the
                # useful final answer promised after a completed tool phase.
                progress_only = tool_calls_metadata and len(response.content or '') < 240 and re.search(
                    r'(?:再|继续|接下来|我将|需要先).{0,40}(?:检索|搜索|查找|调查)|'
                    r"(?:I will|I'll|let me|next I).{0,40}(?:search|look up|investigate)",
                    response.content or '', re.IGNORECASE,
                )
                if progress_only:
                    lc_messages.append(response)
                    return await final_answer('interim_text_without_tool_calls')
                emit('tool_loop.done', executed_tools=executed, response_chars=len(response.content or ''))
                return response.content, tool_calls_metadata

            lc_messages.append(response)
            budget_reached = False
            for call in calls:
                name, args, call_id = call.get('name', 'unknown'), call.get('args', {}), call.get('id', '')
                if round_index >= max_tool_rounds or executed >= max_tool_calls:
                    budget_reached = True
                    result = 'Tool budget reached. Use the evidence already collected to answer now.'
                else:
                    executed += 1
                    selected = next((candidate for candidate in tools if candidate.name == name), None)
                    try:
                        if selected is None:
                            result = f"Unknown tool: {name}"
                        elif hasattr(selected, 'ainvoke'):
                            result = await asyncio.wait_for(selected.ainvoke(args), timeout=tool_timeout)
                        elif hasattr(selected, 'invoke'):
                            result = await asyncio.wait_for(asyncio.to_thread(selected.invoke, args), timeout=tool_timeout)
                        elif asyncio.iscoroutinefunction(selected):
                            result = await asyncio.wait_for(selected(**args), timeout=tool_timeout)
                        else:
                            result = await asyncio.wait_for(asyncio.to_thread(selected, **args), timeout=tool_timeout)
                    except asyncio.TimeoutError:
                        result = f"Tool '{name}' timed out; this result is unavailable."
                    except Exception as exc:
                        logger.warning("Tool %s failed: %s", name, type(exc).__name__)
                        result = f"Tool '{name}' failed: {type(exc).__name__}: {exc}"
                    tool_calls_metadata.append({
                        'tool': name, 'args': args, 'call_id': call_id,
                        'result': str(result)[:200],
                    })
                    emit('tool_loop.tool_done', round=round_index + 1, tool=name, executed_tools=executed)
                # Answer every declared tool ID, including budget-skipped calls,
                # so the next model request has a valid tool-message sequence.
                lc_messages.append(ToolMessage(content=str(result), tool_call_id=call_id))
            if budget_reached or executed >= max_tool_calls:
                return await final_answer('tool_budget')
        raise RuntimeError('Tool loop ended without a final answer')

    except asyncio.TimeoutError as exc:
        # Do not turn a timeout into ten more requests via the generic fallback.
        raise RuntimeError('Chat model request timed out. Please retry the question.') from exc
    except Exception as e:
        if not allow_fallback:
            raise
        error_type = type(e).__name__
        error_msg = str(e)
        logger.error(
            f"Error in tool-enabled chat completion: {error_type}: {error_msg}",
            exc_info=True
        )
        logger.info("Falling back to simple chat completion without tools")
        
        # Fallback to simple chat completion without tools
        response = await create_chat_completion(
            model=model,
            messages=messages,
            temperature=temperature,
            max_tokens=max_tokens,
            llm_provider=llm_provider,
            llm_kwargs=llm_kwargs,
            cost_callback=cost_callback,
            websocket=websocket,
            **kwargs
        )
        return response, []


def create_search_tool(search_function: Callable[[str], Dict]) -> Callable:
    """
    Create a standardized search tool for use with tool-enabled chat completions.
    
    Args:
        search_function: Function that takes a query string and returns search results
        
    Returns:
        LangChain tool function decorated with @tool
    """
    @tool
    def search_tool(query: str) -> str:
        """Search for current events or online information when you need new knowledge that doesn't exist in the current context"""
        try:
            results = search_function(query)
            if results and 'results' in results:
                search_content = f"Search results for '{query}':\n\n"
                for result in results['results'][:5]:
                    search_content += f"Title: {result.get('title', '')}\n"
                    search_content += f"Content: {result.get('content', '')[:300]}...\n"
                    search_content += f"URL: {result.get('url', '')}\n\n"
                return search_content
            else:
                return f"No search results found for: {query}"
        except Exception as e:
            error_type = type(e).__name__
            error_msg = str(e)
            logger.error(
                f"Search tool error: {error_type}: {error_msg}",
                exc_info=True
            )
            # Provide context-aware error messages
            if "api" in error_msg.lower() or "key" in error_msg.lower():
                return f"Search failed: API key issue. Please verify your search API credentials are configured correctly."
            elif "timeout" in error_msg.lower() or "timed out" in error_msg.lower():
                return f"Search timed out. The search request took too long. Please try again with a different query."
            elif "rate limit" in error_msg.lower() or "quota" in error_msg.lower():
                return f"Search rate limit exceeded. Please wait a moment before trying again."
            else:
                return f"Search encountered an error: {error_msg}. Please check your search provider configuration."
    
    return search_tool


def create_custom_tool(
    name: str,
    description: str, 
    function: Callable,
    parameter_schema: Optional[Dict] = None
) -> Callable:
    """
    Create a custom tool for use with tool-enabled chat completions.
    
    Args:
        name: Name of the tool
        description: Description of what the tool does
        function: The actual function to execute
        parameter_schema: Optional schema for function parameters
        
    Returns:
        LangChain tool function decorated with @tool
    """
    @tool
    def custom_tool(*args, **kwargs) -> str:
        try:
            result = function(*args, **kwargs)
            return str(result) if result is not None else "Tool executed successfully"
        except Exception as e:
            error_type = type(e).__name__
            error_msg = str(e)
            logger.error(
                f"Custom tool '{name}' error: {error_type}: {error_msg}",
                exc_info=True
            )
            # Provide informative error message without exposing internal details
            if "validation" in error_msg.lower() or "invalid" in error_msg.lower():
                return f"Tool '{name}' received invalid input. Please check the parameters and try again."
            elif "not found" in error_msg.lower() or "missing" in error_msg.lower():
                return f"Tool '{name}' could not find required resources. Please verify the input data is correct."
            else:
                return f"Tool '{name}' encountered an error: {error_msg}. Please check the tool configuration."
    
    # Set tool metadata
    custom_tool.name = name
    custom_tool.description = description
    
    return custom_tool


# Utility function for common tool patterns
def get_available_providers_with_tools() -> List[str]:
    """
    Get list of LLM providers that support tool calling.
    
    Returns:
        List of provider names that support function calling
    """
    # These are the providers known to support function calling in LangChain
    return [
        "openai",
        "anthropic", 
        "google_genai",
        "azure_openai",
        "fireworks",
        "groq",
        # Note: This list may expand as more providers add function calling support
    ]


def supports_tools(provider: str) -> bool:
    """
    Check if a given provider supports tool calling.
    
    Args:
        provider: LLM provider name
        
    Returns:
        True if provider supports tools, False otherwise
    """
    return provider in get_available_providers_with_tools()
