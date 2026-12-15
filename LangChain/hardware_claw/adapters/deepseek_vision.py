"""Preserve documented multimodal tool inputs with older langchain-deepseek adapters."""
from langchain_deepseek import ChatDeepSeek
from langchain_core.messages import ToolMessage


class VisionChatDeepSeek(ChatDeepSeek):
    def _get_request_payload(self, input_, *, stop=None, **kwargs):
        messages = self._convert_input(input_).to_messages()
        payload = super()._get_request_payload(messages, stop=stop, **kwargs)
        # Current ChatDeepSeek JSON-stringifies ALL tool content, although the
        # official Flash API accepts image_url blocks in tool messages.
        # Restore only actual multimodal ToolMessages, not JSON-looking text.
        for message, wire in zip(messages, payload["messages"], strict=True):
            if (isinstance(message, ToolMessage) and isinstance(message.content, list)
                    and any(isinstance(b, dict) and b.get("type") == "image_url" for b in message.content)):
                from langchain_openai.chat_models.base import _convert_message_to_dict
                wire["content"] = _convert_message_to_dict(message)["content"]
        return payload
