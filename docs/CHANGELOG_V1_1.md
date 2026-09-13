# Korvex Reply Bot v1.1

Updated for the current DeepSeek V4 API.

Changes:
- Replaced retired `deepseek-chat` default with `deepseek-v4-flash`.
- Added `DEEPSEEK_THINKING_ENABLED=false`.
- DeepSeek requests now send the official `thinking` toggle.
- Thinking is disabled by default so Korvex can use temperature-based reply diversity and avoid unnecessary reasoning cost/latency.
- The provider adapter now supports provider-specific request fields without changing Telegram or generation logic.
- `deepseek-v4-pro` can be selected later only by changing the environment model name.
