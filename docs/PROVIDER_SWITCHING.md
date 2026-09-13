# AI provider switching

The Reply Bot uses one interface for all providers.

Current supported names:

- `deepseek`
- `openai`
- `xai`
- `anthropic`
- `gemini`

Set:

```env
REPLY_GENERATOR_PROVIDER=deepseek
REPLY_JUDGE_PROVIDER=deepseek
```

You may mix providers:

```env
REPLY_GENERATOR_PROVIDER=deepseek
REPLY_JUDGE_PROVIDER=gemini
```

The quality system does not depend on one model vendor.

Before production use with a new provider:
1. Run 100+ staging generations.
2. Review repetition patterns.
3. Compare rejection rates.
4. Check unsupported claim rate.
5. Measure actual per-reply cost.
6. Do not switch solely because one model produces prettier text.


## DeepSeek current default

Korvex defaults to:

```env
DEEPSEEK_MODEL=deepseek-v4-flash
DEEPSEEK_THINKING_ENABLED=false
```

To test the higher-cost V4 Pro later:

```env
DEEPSEEK_MODEL=deepseek-v4-pro
```

Keep thinking disabled for the baseline reply-quality benchmark so temperature-based diversity remains effective and costs stay easier to compare.
