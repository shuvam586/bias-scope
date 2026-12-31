import os
import openai
from dotenv import load_dotenv

load_dotenv()

DEFAULT_LLM_MODEL = "nvidia/nemotron-3.5-lightning-30b-a3b"

# `or` rather than a getenv default: GitHub Actions passes an unset variable as "".
LLM_MODEL = os.getenv("LLM_MODEL") or DEFAULT_LLM_MODEL

# Reasoning makes calls ~40x slower and can use up the whole token limit.
LLM_EXTRA_BODY = {"chat_template_kwargs": {"enable_thinking": False}}

openai_client = openai.OpenAI(
    api_key=os.getenv("NVIDIA_API_KEY"),
    base_url="https://integrate.api.nvidia.com/v1",
)
