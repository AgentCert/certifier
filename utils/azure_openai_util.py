"""This module provides an Azure OpenAI client for interacting with Azure OpenAI services."""

import asyncio
import json
import os
import random
import re
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator, Dict, List, Optional, Type, Union

import urllib.error
import urllib.request

import openai
from agent_framework import ChatAgent, ChatMessage
from agent_framework.azure import AzureOpenAIChatClient
from agent_framework.openai import OpenAIChatClient
from utils import custom_errors
from utils.load_config import ConfigLoader
from utils.setup_logging import logger

_AZURE_PLACEHOLDER = "YOUR_RESOURCE"


def _azure_creds_available() -> bool:
    """True when AZURE_OPENAI_ENDPOINT looks like a real, filled-in endpoint."""
    endpoint = os.getenv("AZURE_OPENAI_ENDPOINT", "")
    return bool(endpoint) and _AZURE_PLACEHOLDER not in endpoint


def _local_endpoint_reachable(base_url: str, timeout: float = 2.0) -> bool:
    """True when *base_url* answers on the network within *timeout* seconds.

    Any HTTP response (even 4xx/5xx) counts as reachable — it proves the
    server is running. Only network-level failures (connection refused,
    DNS error, timeout) return False.
    """
    try:
        urllib.request.urlopen(base_url.rstrip("/"), timeout=timeout)
        return True
    except urllib.error.HTTPError:
        return True  # server responded with an HTTP error code — it is up
    except Exception:
        return False


def _build_chat_client(model_config: dict):
    """Build the right agent_framework chat client for a model config entry.

    Priority order:

    1. ``"provider": "openai_compatible"`` in the config entry — explicit
       opt-in, always routes to the local endpoint, no credential check.
       Use this to pin a specific model to Ollama regardless of whether
       Azure creds are present.

    2. Azure credentials available (AZURE_OPENAI_ENDPOINT set and not the
       ``YOUR_RESOURCE`` placeholder) — uses AzureOpenAIChatClient, the
       historical default.

    3. No Azure credentials — auto-falls back to a local OpenAI-compatible
       endpoint (default ``http://127.0.0.1:11434/v1``, override via
       ``OPENAI_COMPATIBLE_BASE_URL``). The model is read from the config
       entry's ``model_id`` field, then ``OPENAI_COMPATIBLE_MODEL_ID``.
       Raises ``RuntimeError`` if the local endpoint is also unreachable,
       so callers get a clear diagnosis rather than a cryptic connection
       error later.

    (agent_framework ships an Ollama-specific package, agent-framework-ollama,
    but as of 1.0.0b260130 it has a version skew against
    agent-framework-core==1.0.0b251223 that breaks import. The plain
    OpenAIChatClient against Ollama's /v1 endpoint works fine instead.)
    """
    if model_config.get("provider") == "openai_compatible":
        return OpenAIChatClient(
            base_url=model_config.get("base_url") or os.getenv("OPENAI_COMPATIBLE_BASE_URL", "http://127.0.0.1:11434/v1"),
            api_key=model_config.get("api_key", os.getenv("OPENAI_COMPATIBLE_API_KEY", "not-needed")),
            model_id=model_config.get("model_id"),
        )

    if _azure_creds_available():
        return AzureOpenAIChatClient(
            endpoint=model_config.get("endpoint", os.getenv("AZURE_OPENAI_ENDPOINT")),
            api_key=model_config.get("api_key", os.getenv("AZURE_OPENAI_API_KEY")),
            deployment_name=model_config.get("deployment_name", os.getenv("AZURE_OPENAI_DEPLOYMENT")),
            api_version=model_config.get("api_version", "2023-05-15"),
        )

    local_base_url = os.getenv("OPENAI_COMPATIBLE_BASE_URL", "http://127.0.0.1:11434/v1")
    model_id = model_config.get("model_id") or os.getenv("OPENAI_COMPATIBLE_MODEL_ID")

    if not _local_endpoint_reachable(local_base_url):
        raise RuntimeError(
            f"AZURE_OPENAI_ENDPOINT is not configured (or still contains the "
            f"'{_AZURE_PLACEHOLDER}' placeholder) and the local fallback endpoint "
            f"is not reachable at {local_base_url}. "
            f"Either set AZURE_OPENAI_ENDPOINT + AZURE_OPENAI_API_KEY, or ensure "
            f"Ollama is running at that address "
            f"(override the address via OPENAI_COMPATIBLE_BASE_URL)."
        )

    logger.warning(
        "AZURE_OPENAI_ENDPOINT is not configured — falling back to local "
        "OpenAI-compatible endpoint at %s (model: %s). "
        "Set AZURE_OPENAI_ENDPOINT + AZURE_OPENAI_API_KEY to use Azure OpenAI instead.",
        local_base_url,
        model_id or "(none — set OPENAI_COMPATIBLE_MODEL_ID)",
    )
    return OpenAIChatClient(
        base_url=local_base_url,
        api_key=os.getenv("OPENAI_COMPATIBLE_API_KEY", "not-needed"),
        model_id=model_id,
    )


class AzureLLMClient:
    """A client for interacting with Azure OpenAI services using agent_framework's AzureOpenAIChatClient.

    Despite the name (kept for backward compatibility), this also supports
    any OpenAI-compatible backend (e.g. a local Ollama server) per model via
    ``_build_chat_client`` -- see that function's docstring.
    """

    # Shared client instance (singleton pattern)
    _shared_client: Optional[Any] = None
    _shared_clients: Dict[str, Any] = {}
    _model_types: Dict[str, str] = {}

    def __init__(self, config: Optional[dict] = {}):
        """
        Initialize the Azure LLM Client.

        Args:
            config: Optional configuration dictionary with model settings.
                   If not provided, uses environment variables for Azure OpenAI config.
        """
        self.config = config.get("models", {}) or {}
        self.model_agents: Dict[str, ChatAgent] = {}

        try:
            # Initialize the shared Azure OpenAI client
            # AzureOpenAIChatClient reads from env vars automatically:
            # AZURE_OPENAI_ENDPOINT, AZURE_OPENAI_API_KEY, AZURE_OPENAI_DEPLOYMENT
            self._clients = self.get_clients(self.config)
            # Store model types for parameter filtering
            for model_name, model_config in self.config.items():
                if isinstance(model_config, dict) and "model_type" in model_config:
                    self.__class__._model_types[model_name] = model_config["model_type"]
            logger.info("AzureLLMClient initialized successfully")
        except Exception as e:
            logger.error(f"Error initializing AzureLLMClient: {str(e)}")
            raise custom_errors.LLMError(
                f"Error in {self.__class__.__name__}.__init__: {str(e)}",
                e,
            ) from e

    @classmethod
    def get_client(cls, config: dict) -> Any:
        """Get or create shared chat client instance (Azure or OpenAI-compatible, see _build_chat_client)."""
        if cls._shared_client is None:
            cls._shared_client = _build_chat_client(config.get("gpt-4o", {}))
        return cls._shared_client

    @classmethod
    def get_clients(cls, config: dict) -> Dict[str, Any]:
        """
        Get or create shared chat client instances for all models in config
        (Azure or OpenAI-compatible per model -- see _build_chat_client).
        Args:
            config: Configuration dictionary containing model settings
        Returns:
            Dictionary of model_name -> chat client instances
        """
        for model_name, model_config in config.items():
            # Skip if client already exists for this model
            if model_name in cls._shared_clients:
                continue

            try:
                client = _build_chat_client(model_config)
                cls._shared_clients[model_name] = client
                logger.info(
                    f"Created {'OpenAI-compatible' if model_config.get('provider') == 'openai_compatible' else 'Azure OpenAI'} "
                    f"client for model: {model_name}"
                )
            except Exception as e:
                # Don't let one misconfigured/unused model entry (e.g. an
                # embedding_model still pointing at unset Azure env vars)
                # crash construction for every OTHER correctly-configured
                # model. The failure resurfaces later, with clear
                # attribution, only if this specific model_name is actually
                # requested via call_llm -- _get_or_create_agent already
                # falls back to get_client()'s default when a model has no
                # client, so a genuinely unused entry never causes trouble.
                logger.warning(
                    f"Skipping client creation for model '{model_name}' "
                    f"(will fail later if this model is actually requested): {e}"
                )
                continue

        return cls._shared_clients

    def _get_or_create_agent(
        self,
        model_name: str,
        system_prompt: str = "",
        tools: Optional[List[Any]] = None,
    ) -> ChatAgent:
        """
        Get or create a ChatAgent for the specified model.

        Args:
            model_name: Identifier for the model/agent
            system_prompt: System instructions for the agent
            tools: Optional list of tools for the agent

        Returns:
            ChatAgent instance
        """
        cache_key = f"{model_name}_{hash(system_prompt)}"

        # Strip variant suffixes (e.g. "_structured") so the cache key stays
        # unique per prompt variant while the client lookup hits the base model.
        client_key = model_name.removesuffix("_structured")
        if client_key in self._clients:
            client = self._clients.get(client_key)
        else:
            logger.warning(
                f"No specific client found for model '{model_name}'. Using default client."
            )
            client = self.get_client(self.config)

        if cache_key not in self.model_agents:
            self.model_agents[cache_key] = ChatAgent(
                chat_client=client,
                instructions=system_prompt,
                agent_name=model_name,
                tools=tools or [],
            )

        return self.model_agents[cache_key]

    def is_reasoning_model(self, model_name: str) -> bool:
        """Check if a model is a reasoning model that doesn't support temperature or max_tokens."""
        return self._model_types.get(model_name, "standard") == "reasoning"

    def _convert_messages_to_chat_messages(
        self, messages: Union[List[Dict[str, str]], List[ChatMessage], str]
    ) -> List[ChatMessage]:
        """
        Convert various message formats to ChatMessage list.

        Args:
            messages: Messages in dict format, ChatMessage format, or string

        Returns:
            List of ChatMessage objects
        """
        if isinstance(messages, str):
            return [ChatMessage(role="user", text=messages)]

        chat_messages = []
        for msg in messages:
            if isinstance(msg, ChatMessage):
                chat_messages.append(msg)
            elif isinstance(msg, dict):
                role = msg.get("role", "user")
                content = msg.get("content", msg.get("text", ""))
                chat_messages.append(ChatMessage(role=role, text=content))

        return chat_messages

    async def call_llm(
        self,
        model_name: str,
        messages: Union[List[Dict[str, str]], List[ChatMessage], str],
        temperature: float = 0.7,
        max_tokens: int = 800,
        system_prompt: str = "",
        logging_extra: Optional[Dict] = None,
        max_retries: int = 3,
        initial_delay: float = 1.0,
        **kwargs,
    ) -> tuple:
        """
        Call the LLM with exponential backoff + retry for rate limits.

        Args:
            model_name: Identifier for the model/agent
            messages: List of messages or single message string
            temperature: Temperature for generation (note: may be limited by agent_framework)
            max_tokens: Maximum tokens for completion
            system_prompt: System instructions for the agent
            logging_extra: Additional logging context
            max_retries: Max retry attempts for 429 errors (default: 3)
            initial_delay: Initial backoff delay in seconds (default: 1.0)
            **kwargs: Additional arguments

        Returns:
            Tuple of (response_dict, usage_dict)
        """
        logging_extra = logging_extra or {}
        attempt = 0
        last_exception = None

        while attempt <= max_retries:
            try:
                # Create or get agent
                agent = self._get_or_create_agent(
                    model_name=model_name,
                    system_prompt=system_prompt,
                )

                # Convert messages to ChatMessage format
                chat_messages = self._convert_messages_to_chat_messages(messages)

                # Build generation kwargs — reasoning models (o-series, GPT-5)
                # don't support temperature.
                gen_kwargs: Dict[str, Any] = {}
                if not self.is_reasoning_model(model_name):
                    gen_kwargs["temperature"] = temperature

                # Run the agent
                result = await agent.run(messages=chat_messages, **gen_kwargs)

                # Try to parse as JSON, otherwise return as text
                try:
                    response_text = result.text
                    # Strip markdown code fences if present
                    if response_text.startswith("```json"):
                        response_text = response_text[7:]
                    if response_text.startswith("```"):
                        response_text = response_text[3:]
                    if response_text.endswith("```"):
                        response_text = response_text[:-3]
                    response_content = json.loads(response_text.strip())
                except json.JSONDecodeError:
                    response_content = {"response": result.text}

                return response_content, {
                    "input_tokens": result.usage_details.input_token_count,
                    "output_tokens": result.usage_details.output_token_count,
                    "total_tokens": result.usage_details.total_token_count,
                }

            except custom_errors.MyCustomError as specific_error:
                raise specific_error
            except Exception as e:
                error_str = str(e)
                is_rate_limit = "429" in error_str or "too_many_requests" in error_str.lower()
                last_exception = e

                if is_rate_limit and attempt < max_retries:
                    # Exponential backoff with jitter
                    delay = initial_delay * (2 ** attempt) + random.uniform(0, 0.1 * (2 ** attempt))
                    logger.warning(
                        f"Rate limit hit (429). Retrying in {delay:.2f}s "
                        f"(attempt {attempt + 1}/{max_retries})...",
                        extra=logging_extra,
                    )
                    await asyncio.sleep(delay)
                    attempt += 1
                else:
                    logger.error(f"Error in call_llm: {error_str}", extra=logging_extra)
                    raise custom_errors.LLMError(
                        f"Error in {self.__class__.__name__}.call_llm: {error_str}",
                        e,
                    ) from e

        # All retries exhausted
        logger.error(
            f"All {max_retries} retries exhausted for LLM call",
            extra=logging_extra,
        )
        raise custom_errors.LLMError(
            f"Error in {self.__class__.__name__}.call_llm: All retries exhausted",
            last_exception,
        ) from last_exception

    async def _run_with_rate_limit_retry(
        self,
        agent,
        chat_messages,
        gen_kwargs: Dict[str, Any],
        logging_extra: Dict,
        max_retries: int = 6,
        initial_delay: float = 5.0,
        max_delay: float = 60.0,
    ):
        """agent.run() with backoff on 429. Azure token limits are per minute,
        so waits are seconds-to-a-minute, honouring "retry after N seconds"
        when the error carries it."""
        attempt = 0
        while True:
            try:
                return await agent.run(messages=chat_messages, **gen_kwargs)
            except Exception as e:  # noqa: BLE001 - re-raised below
                error_str = str(e)
                is_rate_limit = "429" in error_str or "too_many_requests" in error_str.lower() \
                    or "rate_limit_exceeded" in error_str
                if not is_rate_limit or attempt >= max_retries:
                    raise
                hinted = re.search(r"retry after (\d+) seconds?", error_str, re.IGNORECASE)
                delay = float(hinted.group(1)) + 1 if hinted else initial_delay * (2 ** attempt)
                delay = min(delay, max_delay) + random.uniform(0, 1)
                attempt += 1
                logger.warning(
                    f"Rate limit hit (429) in structured output. Retrying in {delay:.1f}s "
                    f"(attempt {attempt}/{max_retries})...",
                    extra=logging_extra,
                )
                await asyncio.sleep(delay)

    async def with_structured_output(
        self,
        model_name: str,
        messages: Union[List[Dict[str, str]], List[ChatMessage], str],
        output_format: Type,
        temperature: float = 0.7,
        max_tokens: int = 800,
        system_prompt: str = "",
        logging_extra: Optional[Dict] = None,
    ) -> tuple:
        """
        Call the LLM with structured output using Pydantic model.

        Args:
            model_name: Identifier for the model/agent
            messages: List of messages or single message string
            output_format: Pydantic model class for structured output
            temperature: Temperature for generation
            max_tokens: Maximum tokens for completion
            system_prompt: System instructions for the agent
            logging_extra: Additional logging context

        Returns:
            Tuple of (structured_response, cost)
        """
        logging_extra = logging_extra or {}

        try:
            # Create agent with structured output instructions
            structured_prompt = system_prompt
            if output_format:
                # Add schema information to help guide structured output
                schema_info = ""
                if hasattr(output_format, "model_json_schema"):
                    schema_info = f"\n\nRespond in JSON format matching this schema:\n{json.dumps(output_format.model_json_schema(), indent=2)}"
                structured_prompt = f"{system_prompt}{schema_info}"

            agent = self._get_or_create_agent(
                model_name=f"{model_name}_structured",
                system_prompt=structured_prompt,
            )

            # Convert messages to ChatMessage format
            chat_messages = self._convert_messages_to_chat_messages(messages)

            # Build generation kwargs — reasoning models (o-series, GPT-5)
            # don't support temperature.
            gen_kwargs: Dict[str, Any] = {}
            if not self.is_reasoning_model(model_name):
                gen_kwargs["temperature"] = temperature

            # Run the agent; a 429 (token rate limit) is retried, otherwise
            # the caller drops the whole batch and its metrics silently.
            result = await self._run_with_rate_limit_retry(
                agent, chat_messages, gen_kwargs, logging_extra
            )

            # Parse and validate with Pydantic model
            try:
                response_text = result.text
                # Try to extract JSON from the response
                if response_text.startswith("```json"):
                    response_text = response_text[7:]
                if response_text.startswith("```"):
                    response_text = response_text[3:]
                if response_text.endswith("```"):
                    response_text = response_text[:-3]

                response_data = json.loads(response_text.strip())

                if output_format and hasattr(output_format, "model_validate"):
                    structured_response = output_format.model_validate(response_data)
                else:
                    structured_response = response_data

            except (json.JSONDecodeError, Exception) as parse_error:
                logger.warning(
                    f"Failed to parse structured output: {parse_error}. Returning raw text."
                )
                structured_response = {"response": result.text}

            return structured_response, {
                "input_tokens": result.usage_details.input_token_count,
                "output_tokens": result.usage_details.output_token_count,
                "total_tokens": result.usage_details.total_token_count,
            }

        except custom_errors.MyCustomError as specific_error:
            raise specific_error
        except Exception as e:
            logger.error(
                f"Error in with_structured_output: {str(e)}", extra=logging_extra
            )
            raise custom_errors.LLMError(
                f"Error in {self.__class__.__name__}.with_structured_output: {str(e)}",
                e,
            ) from e

    async def get_chat_completion(
        self,
        model_name: str,
        messages: Union[List[Dict[str, str]], List[ChatMessage], str],
        temperature: float = 0.7,
        max_tokens: int = 800,
        system_prompt: str = "",
        logging_extra: Optional[Dict] = None,
    ) -> tuple:
        """
        Asynchronously get chat completion from Azure OpenAI.

        Args:
            model_name: The key for the model/agent
            messages: List of messages for the chat completion
            temperature: Temperature for the chat completion
            max_tokens: Maximum tokens for the chat completion
            system_prompt: System instructions for the agent
            logging_extra: Additional logging context

        Returns:
            Tuple of (response, cost)
        """
        return await self.call_llm(
            model_name=model_name,
            messages=messages,
            temperature=temperature,
            max_tokens=max_tokens,
            system_prompt=system_prompt,
            logging_extra=logging_extra,
        )

    async def run_agent(
        self,
        agent_name: str,
        messages: Union[List[Dict[str, str]], List[ChatMessage], str],
        system_prompt: str = "",
        tools: Optional[List[Any]] = None,
    ) -> Dict[str, Any]:
        """
        Run a ChatAgent with optional tools.

        Args:
            agent_name: Name for the agent
            messages: Messages to send to the agent
            system_prompt: System instructions
            tools: Optional list of tools/functions for the agent

        Returns:
            Dict with agent response
        """
        try:
            agent = self._get_or_create_agent(
                model_name=agent_name, system_prompt=system_prompt, tools=tools
            )

            chat_messages = self._convert_messages_to_chat_messages(messages)
            result = await agent.run(messages=chat_messages)

            return {
                "agent": agent_name,
                "response": result.text,
                "success": True,
                "usage": {
                    "input_tokens": result.usage_details.input_token_count,
                    "output_tokens": result.usage_details.output_token_count,
                    "total_tokens": result.usage_details.total_token_count,
                },
            }

        except Exception as e:
            logger.error(f"Error in run_agent: {str(e)}")
            return {
                "agent": agent_name,
                "response": f"Error: {str(e)}",
                "success": False,
                "error": str(e),
            }

    async def run_agent_stream(
        self,
        agent_name: str,
        messages: Union[List[Dict[str, str]], List[ChatMessage], str],
        system_prompt: str = "",
        tools: Optional[List[Any]] = None,
    ):
        """
        Run a ChatAgent with streaming response.

        Args:
            agent_name: Name for the agent
            messages: Messages to send to the agent
            system_prompt: System instructions
            tools: Optional list of tools/functions for the agent

        Yields:
            Streaming text updates from the agent
        """
        try:
            agent = self._get_or_create_agent(
                model_name=agent_name, system_prompt=system_prompt, tools=tools
            )

            chat_messages = self._convert_messages_to_chat_messages(messages)

            async for update in agent.run_stream(messages=chat_messages):
                yield update.text

        except Exception as e:
            logger.error(f"Error in run_agent_stream: {str(e)}")
            yield f"Error: {str(e)}"

    async def close(self):
        """Close all client sessions properly."""
        # agent_framework handles connection cleanup internally
        self.model_agents.clear()
        logger.info("AzureLLMClient closed")

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        await self.close()

    @classmethod
    async def warmup(cls):
        """Warm up the client to reduce first-call latency."""
        try:
            client = cls.get_client()
            warmup_agent = ChatAgent(
                chat_client=client,
                instructions="You are a test agent",
                agent_name="WarmupAgent",
            )
            await warmup_agent.run(messages=[ChatMessage(role="user", text="Hi")])
            logger.info("AzureLLMClient warmed up successfully")
        except Exception as e:
            logger.warning(f"AzureLLMClient warmup failed (non-critical): {e}")


if __name__ == "__main__":
    import asyncio

    async def main():

        config = ConfigLoader.load_config()
        # Example usage
        client = AzureLLMClient(config=config)

        # Test basic chat completion
        response, cost = await client.get_chat_completion(
            model_name="gpt-4o",
            messages=[{"role": "user", "content": "Hello, how are you?"}],
            system_prompt="You are a helpful assistant.",
        )
        print(f"Response: {response}")

        await client.close()

    asyncio.run(main())
