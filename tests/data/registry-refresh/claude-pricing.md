# Pricing

All prices are in USD.

## Model pricing

| Model | Base input tokens | 5m cache writes | 1h cache writes | Cache hits and refreshes | Output tokens |
| :---- | :---- | :---- | :---- | :---- | :---- |
| Claude Opus 8 (for prompts up to 100,000 tokens) | $1 / MTok | $1.25 / MTok | $2 / MTok | $0.10 / MTok<sup>2</sup> | $5 / MTok |
| Claude Opus 8 (for prompts over 100,000 tokens) | $2 / MTok | $2.50 / MTok | $4 / MTok | — | $10 / MTok |

*<sup>2 Cache hits and refreshes on Claude Opus 8 are priced at 0.1x the base input price.</sup>*
