# OpenRouter Models Table

Total models: 464

| Provider | Model ID | Name | Context | Modality | Input | Output | Input $/M | Output $/M | Intel | Coding | Agentic | Reasoning | Created |
|----------|----------|------|---------|----------|------|-------|-----------|------------|-------|--------|---------|-----------|---------|
| aion-labs | aion-labs/aion-3.5 | AionLabs: Aion 3.5 | 262,144 | text->text | text | text | $3.0000 | $6.0000 | - | - | - | Mandatory | 2026-09-23 |
| aion-labs | aion-labs/aion-3.5-mini | AionLabs: Aion 3.5 Mini | 262,144 | text->text | text | text | $0.7000 | $1.4000 | - | - | - | Mandatory | 2026-09-23 |
| aion-labs | aion-labs/aion-2.0 | AionLabs: Aion-2.0 | 131,072 | text->text | text | text | $0.8000 | $1.6000 | - | - | - | Mandatory | 2026-02-24 |
| aion-labs | aion-labs/aion-3.0 | AionLabs: Aion-3.0 | 131,072 | text->text | text | text | $3.0000 | $6.0000 | - | - | - | Mandatory | 2026-07-08 |
| aion-labs | aion-labs/aion-3.0-mini | AionLabs: Aion-3.0-Mini | 131,072 | text->text | text | text | $0.7000 | $1.4000 | - | - | - | Mandatory | 2026-07-08 |
| aion-labs | aion-labs/aion-rp-llama-3.1-8b | AionLabs: Aion-RP 1.0 (8B) | 32,768 | text->text | text | text | $0.8000 | $1.6000 | - | - | - | Optional | 2025-02-05 |
| amazon | amazon/ergo-1.0 | Amazon Ergo | 1,048,576 | text->text | text | text | $1.0000 | $3.0000 | 38 | - | - | Mandatory | 2026-12-02 |
| amazon | amazon/ergo-1.0:tee | Amazon Ergo (TEE) | 1,048,576 | text->text | text | text | $0.7650 | $2.3850 | 38 | - | - | Mandatory | 2026-12-02 |
| amazon | amazon/nova-2-lite-v1 | Amazon: Nova 2 Lite | 1,000,000 | text+image+file+video->text | text,image,video,file | text | $0.3300 | $2.7500 | - | - | - | Optional | 2025-12-03 |
| amazon | amazon/nova-lite-v1 | Amazon: Nova Lite 1.0 | 300,000 | text+image->text | text,image | text | $0.0600 | $0.2400 | - | - | - | Optional | 2024-12-06 |
| amazon | amazon/nova-micro-v1 | Amazon: Nova Micro 1.0 | 128,000 | text->text | text | text | $0.0350 | $0.1400 | - | - | - | Optional | 2024-12-06 |
| amazon | amazon/nova-pro-v1 | Amazon: Nova Pro 1.0 | 300,000 | text+image->text | text,image | text | $0.8000 | $3.2000 | - | - | - | Optional | 2024-12-06 |
| anthropic | anthropic/claude-fable-5 | Anthropic: Claude Fable 5 | 1,000,000 | text+image+file->text | text,image,file | text | $10.0000 | $50.0000 | - | - | - | Mandatory | 2026-06-09 |
| anthropic | anthropic/claude-fable-5:batch | Anthropic: Claude Fable 5 (batch) | 1,000,000 | text+image+file->text | text,image,file | text | $5.0000 | $25.0000 | - | - | - | Mandatory | 2026-06-09 |
| anthropic | anthropic/claude-fable-5.1 | Anthropic: Claude Fable 5.1 | 1,000,000 | text+image+file->text | text,image,file | text | $10.0000 | $50.0000 | 50 | - | - | Mandatory | 2026-09-02 |
| anthropic | anthropic/claude-fable-5.1:batch | Anthropic: Claude Fable 5.1 (batch) | 1,000,000 | text+image+file->text | text,image,file | text | $5.0000 | $25.0000 | 50 | - | - | Mandatory | 2026-09-02 |
| anthropic | anthropic/claude-fable-5.2 | Anthropic: Claude Fable 5.2 | 1,000,000 | text+image+file->text | text,image,file | text | $8.0000 | $40.0000 | 65 | - | - | Mandatory | 2026-11-10 |
| anthropic | anthropic/claude-fable-5.2:batch | Anthropic: Claude Fable 5.2 (batch) | 1,000,000 | text+image+file->text | text,image,file | text | $4.0000 | $20.0000 | 65 | - | - | Mandatory | 2026-11-10 |
| anthropic | anthropic/claude-haiku-4.5 | Anthropic: Claude Haiku 4.5 | 200,000 | text+image+file->text | text,image,file | text | $1.0000 | $5.0000 | 7 | - | - | Optional | 2025-10-16 |
| anthropic | anthropic/claude-haiku-4.5:batch | Anthropic: Claude Haiku 4.5 (batch) | 200,000 | text+image+file->text | text,image,file | text | $0.5000 | $2.5000 | 7 | - | - | Optional | 2025-10-16 |
| anthropic | anthropic/claude-haiku-5.5 | Anthropic: Claude Haiku 5.5 | 1,000,000 | text+image+file->text | text,image,file | text | $0.1000 | $0.5000 | 37 | - | - | Optional | 2026-10-08 |
| anthropic | anthropic/claude-haiku-5.5:batch | Anthropic: Claude Haiku 5.5 (batch) | 1,000,000 | text+image+file->text | text,image,file | text | $0.0500 | $0.2500 | 37 | - | - | Optional | 2026-10-08 |
| anthropic | anthropic/claude-mythos-5 | Anthropic: Claude Mythos 5 | 1,000,000 | text+image+file->text | text,image,file | text | $10.0000 | $50.0000 | - | - | - | Mandatory | 2026-10-29 |
| anthropic | anthropic/claude-mythos-5.1 | Anthropic: Claude Mythos 5.1 | 1,000,000 | text+image+file->text | text,image,file | text | $10.0000 | $50.0000 | - | - | - | Mandatory | 2026-10-29 |
| anthropic | anthropic/claude-mythos-5.2 | Anthropic: Claude Mythos 5.2 | 1,000,000 | text+image+file->text | text,image,file | text | $8.0000 | $40.0000 | - | - | - | Mandatory | 2026-11-09 |
| anthropic | anthropic/claude-opus-4.1 | Anthropic: Claude Opus 4.1 | 200,000 | text+image+file->text | image,text,file | text | $15.0000 | $75.0000 | - | - | - | Optional | 2025-08-06 |
| anthropic | anthropic/claude-opus-4.1:batch | Anthropic: Claude Opus 4.1 (batch) | 200,000 | text+image+file->text | image,text,file | text | $7.5000 | $37.5000 | - | - | - | Optional | 2025-08-06 |
| anthropic | anthropic/claude-opus-4.5 | Anthropic: Claude Opus 4.5 | 200,000 | text+image+file->text | file,image,text | text | $5.0000 | $25.0000 | - | - | - | Optional | 2025-11-25 |
| anthropic | anthropic/claude-opus-4.5:batch | Anthropic: Claude Opus 4.5 (batch) | 200,000 | text+image+file->text | file,image,text | text | $2.5000 | $12.5000 | - | - | - | Optional | 2025-11-25 |
| anthropic | anthropic/claude-opus-4.6 | Anthropic: Claude Opus 4.6 | 1,000,000 | text+image+file->text | text,image,file | text | $5.0000 | $25.0000 | - | - | - | Optional | 2026-02-04 |
| anthropic | anthropic/claude-opus-4.6:batch | Anthropic: Claude Opus 4.6 (batch) | 1,000,000 | text+image+file->text | text,image,file | text | $2.5000 | $12.5000 | - | - | - | Optional | 2026-02-04 |
| anthropic | anthropic/claude-opus-4.7 | Anthropic: Claude Opus 4.7 | 1,000,000 | text+image+file->text | text,image,file | text | $5.0000 | $25.0000 | - | - | - | Optional | 2026-04-16 |
| anthropic | anthropic/claude-opus-4.7:batch | Anthropic: Claude Opus 4.7 (batch) | 1,000,000 | text+image+file->text | text,image,file | text | $2.5000 | $12.5000 | - | - | - | Optional | 2026-04-16 |
| anthropic | anthropic/claude-opus-4.8 | Anthropic: Claude Opus 4.8 | 1,000,000 | text+image+file->text | text,image,file | text | $5.0000 | $25.0000 | - | - | - | Optional | 2026-05-28 |
| anthropic | anthropic/claude-opus-4.8:batch | Anthropic: Claude Opus 4.8 (batch) | 1,000,000 | text+image+file->text | text,image,file | text | $2.5000 | $12.5000 | - | - | - | Optional | 2026-05-28 |
| anthropic | anthropic/claude-opus-5 | Anthropic: Claude Opus 5 | 1,000,000 | text+image+file->text | text,image,file | text | $5.0000 | $25.0000 | 44 | - | - | Default | 2026-07-25 |
| anthropic | anthropic/claude-opus-5:batch | Anthropic: Claude Opus 5 (batch) | 1,000,000 | text+image+file->text | text,image,file | text | $2.5000 | $12.5000 | 44 | - | - | Default | 2026-07-25 |
| anthropic | anthropic/claude-opus-5.5 | Anthropic: Claude Opus 5.5 | 1,000,000 | text+image+file->text | text,image,file | text | $4.0000 | $20.0000 | 59 | - | - | Mandatory | 2026-09-23 |
| anthropic | anthropic/claude-opus-5.5:batch | Anthropic: Claude Opus 5.5 (batch) | 1,000,000 | text+image+file->text | text,image,file | text | $2.0000 | $10.0000 | 59 | - | - | Mandatory | 2026-09-23 |
| anthropic | anthropic/claude-sonnet-4.5 | Anthropic: Claude Sonnet 4.5 | 1,000,000 | text+image+file->text | text,image,file | text | $3.0000 | $15.0000 | - | - | - | Optional | 2025-09-30 |
| anthropic | anthropic/claude-sonnet-4.6 | Anthropic: Claude Sonnet 4.6 | 1,000,000 | text+image+file->text | text,image,file | text | $3.0000 | $15.0000 | - | - | - | Optional | 2026-02-17 |
| anthropic | anthropic/claude-sonnet-4.6:batch | Anthropic: Claude Sonnet 4.6 (batch) | 1,000,000 | text+image+file->text | text,image,file | text | $1.5000 | $7.5000 | - | - | - | Optional | 2026-02-17 |
| anthropic | anthropic/claude-sonnet-5 | Anthropic: Claude Sonnet 5 | 1,000,000 | text+image+file->text | text,image,file | text | $2.0000 | $10.0000 | - | - | - | Default | 2026-07-01 |
| anthropic | anthropic/claude-sonnet-5:batch | Anthropic: Claude Sonnet 5 (batch) | 1,000,000 | text+image+file->text | text,image,file | text | $1.0000 | $5.0000 | - | - | - | Default | 2026-07-01 |
| anthropic | anthropic/claude-sonnet-5.5 | Anthropic: Claude Sonnet 5.5 | 1,000,000 | text+image+file->text | text,image,file | text | $2.0000 | $10.0000 | 55 | - | - | Mandatory | 2026-09-29 |
| anthropic | anthropic/claude-sonnet-5.5:batch | Anthropic: Claude Sonnet 5.5 (batch) | 1,000,000 | text+image+file->text | text,image,file | text | $1.0000 | $5.0000 | 55 | - | - | Mandatory | 2026-09-29 |
| baidu | baidu/ernie-5.5-flash-preview | Baidu: ERNIE-5.5-Flash-Preview | 1,024,000 | text->text | text | text | $0.2800 | $1.1300 | 31 | - | - | Default | 2026-11-11 |
| baidu | baidu/ernie-light-dt-1.0-intl | Baidu: ERNIE-Light-DT-1.0 | 1,024,000 | text->text | text | text | $1.1300 | $3.9400 | - | - | - | Default | 2026-11-11 |
| bytedance | bytedance/ui-tars-1.5-7b | ByteDance: UI-TARS 7B  | 128,000 | text+image->text | image,text | text | $0.1000 | $0.2000 | - | - | - | Optional | 2025-07-23 |
| bytedance-seed | bytedance-seed/seed-2-1-turbo | ByteDance Seed: Seed 2.1 Turbo | 262,144 | text+image+video->text | text,image,video | text | $0.5000 | $2.5000 | - | - | - | Optional | 2026-08-13 |
| bytedance-seed | bytedance-seed/seed-2.0-lite | ByteDance Seed: Seed-2.0-Lite | 262,144 | text+image+video->text | text,image,video | text | $0.2500 | $2.0000 | - | - | - | Optional | 2026-03-10 |
| bytedance-seed | bytedance-seed/seed-2.0-mini | ByteDance Seed: Seed-2.0-Mini | 262,144 | text+image+video->text | text,image,video | text | $0.1000 | $0.4000 | - | - | - | Optional | 2026-02-27 |
| cognitivecomputations | cognitivecomputations/dolphin-mistral-24b-venice-edition | Venice: Uncensored | 128,000 | text->text | text | text | $0.2000 | $0.9000 | - | - | - | Optional | 2025-07-10 |
| cohere | cohere/command-a | Cohere: Command A | 256,000 | text->text | text | text | $2.5000 | $10.0000 | - | - | - | Optional | 2025-03-14 |
| cohere | cohere/command-a-plus | Cohere: Command A+ | 192,000 | text+image->text | text,image | text | $0.3000 | $1.5000 | 6 | - | - | Optional | 2026-09-23 |
| cohere | cohere/command-r-08-2024 | Cohere: Command R (08-2024) | 128,000 | text->text | text | text | $0.1500 | $0.6000 | - | - | - | Optional | 2024-08-30 |
| cohere | cohere/command-r-plus-08-2024 | Cohere: Command R+ (08-2024) | 128,000 | text->text | text | text | $2.5000 | $10.0000 | - | - | - | Optional | 2024-08-30 |
| cohere | cohere/command-r7b-12-2024 | Cohere: Command R7B (12-2024) | 128,000 | text->text | text | text | $0.0375 | $0.1500 | - | - | - | Optional | 2024-12-14 |
| deepseek | deepseek/deepseek-chat | DeepSeek: DeepSeek V3 | 163,840 | text->text | text | text | $0.3200 | $0.8900 | - | - | - | Optional | 2024-12-27 |
| deepseek | deepseek/deepseek-chat-v3-0324 | DeepSeek: DeepSeek V3 0324 | 163,840 | text->text | text | text | $0.2500 | $1.0000 | - | - | - | Optional | 2025-03-24 |
| deepseek | deepseek/deepseek-chat-v3.1 | DeepSeek: DeepSeek V3.1 | 163,840 | text->text | text | text | $0.2500 | $0.9500 | - | - | - | Optional | 2025-08-21 |
| deepseek | deepseek/deepseek-v3.1-terminus | DeepSeek: DeepSeek V3.1 Terminus | 163,840 | text->text | text | text | $0.2700 | $1.0000 | - | - | - | Optional | 2025-09-22 |
| deepseek | deepseek/deepseek-v3.2 | DeepSeek: DeepSeek V3.2 | 163,840 | text->text | text | text | $0.2800 | $0.4200 | - | - | - | Optional | 2025-12-01 |
| deepseek | deepseek/deepseek-v3.2-exp | DeepSeek: DeepSeek V3.2 Exp | 163,840 | text->text | text | text | $0.2700 | $0.4100 | - | - | - | Optional | 2025-09-29 |
| deepseek | deepseek/deepseek-v4-flash | DeepSeek: DeepSeek V4 Flash 0423 | 1,048,576 | text->text | text | text | $0.0900 | $0.1800 | - | - | - | Optional | 2026-04-24 |
| deepseek | deepseek/deepseek-v4-flash-0731 | DeepSeek: DeepSeek V4 Flash 0731 | 1,048,576 | text->text | text | text | $0.0600 | $0.1800 | - | - | - | Default | 2026-07-31 |
| deepseek | deepseek/deepseek-v4-flash-0731:batch | DeepSeek: DeepSeek V4 Flash 0731 (batch) | 1,048,576 | text->text | text | text | $0.0480 | $0.1440 | - | - | - | Default | 2026-07-31 |
| deepseek | deepseek/deepseek-v4-flash-vision-exp | DeepSeek: DeepSeek V4 Flash Vision Exp | 1,048,576 | text+image->text | text,image | text | $0.2156 | $0.6468 | - | - | - | Default | 2026-08-21 |
| deepseek | deepseek/deepseek-v4-pro | DeepSeek: DeepSeek V4 Pro 0423 | 1,048,576 | text->text | text | text | $0.7657 | $1.5793 | 21 | - | - | Optional | 2026-04-24 |
| deepseek | deepseek/deepseek-v4-pro-0813 | DeepSeek: DeepSeek V4 Pro 0813 | 1,048,576 | text->text | text | text | $0.5500 | $2.0000 | 23 | - | - | Optional | 2026-08-12 |
| deepseek | deepseek/deepseek-v4.1-flash | DeepSeek: DeepSeek V4.1 Flash | 1,048,576 | text+image->text | text,image | text | $0.1200 | $0.4800 | - | - | - | Default | 2026-09-10 |
| deepseek | deepseek/deepseek-v4.1-flash:batch | DeepSeek: DeepSeek V4.1 Flash (batch) | 1,048,576 | text+image->text | text,image | text | $0.0500 | $0.1500 | - | - | - | Default | 2026-09-10 |
| deepseek | deepseek/deepseek-v4.1-flash-1017 | DeepSeek: DeepSeek V4.1 Flash 1017 | 1,048,576 | text+image->text | text,image | text | $0.0450 | $0.2500 | 32 | - | - | Default | 2026-10-17 |
| deepseek | deepseek/deepseek-v4.1-flash-1017:tee | DeepSeek: DeepSeek V4.1 Flash 1017 (TEE) | 1,048,576 | text+image->text | text,image | text | $0.3000 | $1.2000 | 32 | - | - | Default | 2026-10-17 |
| deepseek | deepseek/deepseek-v4.1-flash-1017:batch | DeepSeek: DeepSeek V4.1 Flash 1017 (batch) | 1,048,576 | text+image->text | text,image | text | $0.0350 | $0.1490 | 32 | - | - | Default | 2026-10-17 |
| deepseek | deepseek/deepseek-r1-0528 | DeepSeek: R1 0528 | 163,840 | text->text | text | text | $0.5000 | $2.1500 | - | - | - | Mandatory | 2025-05-29 |
| elorian | elorian/glimpse | Elorian: Glimpse | 262,144 | text+image+video->text | text,image,video | text | $0.6000 | $3.0000 | - | - | - | Optional | 2026-10-17 |
| fireworks | fireworks/ember-1 | Fireworks: Ember-1 | 1,048,576 | text+image->text | text,image | text | $3.0000 | $15.0000 | - | - | - | Default | 2026-09-24 |
| google | google/gemini-2.5-flash-lite | Google: Gemini 2.5 Flash Lite | 1,048,576 | text+image+file+audio+video->text | text,image,file,audio,video | text | $0.1000 | $0.4000 | - | - | - | Optional | 2025-07-23 |
| google | google/gemini-2.5-pro-preview | Google: Gemini 2.5 Pro Preview 06-05 | 1,048,576 | text+image+file+audio->text | file,image,text,audio | text | $1.2500 | $10.0000 | - | - | - | Mandatory | 2025-06-05 |
| google | google/gemini-3-flash-preview | Google: Gemini 3 Flash Preview | 1,048,576 | text+image+file+audio+video->text | text,image,file,audio,video | text | $0.5000 | $3.0000 | - | - | - | Optional | 2025-12-17 |
| google | google/gemini-3-flash-preview:batch | Google: Gemini 3 Flash Preview (batch) | 1,048,576 | text+image+file+audio+video->text | text,image,file,audio,video | text | $0.2500 | $1.5000 | - | - | - | Optional | 2025-12-17 |
| google | google/gemini-3.1-flash-lite | Google: Gemini 3.1 Flash Lite | 1,048,576 | text+image+file+audio+video->text | text,image,video,file,audio | text | $0.2500 | $1.5000 | - | - | - | Default | 2026-05-07 |
| google | google/gemini-3.1-flash-lite:batch | Google: Gemini 3.1 Flash Lite (batch) | 1,048,576 | text+image+file+audio+video->text | text,image,video,file,audio | text | $0.1250 | $0.7500 | - | - | - | Default | 2026-05-07 |
| google | google/gemini-3.1-flash-lite-preview | Google: Gemini 3.1 Flash Lite Preview | 1,048,576 | text+image+file+audio+video->text | text,image,video,file,audio | text | $0.2500 | $1.5000 | 6 | - | - | Default | 2026-03-03 |
| google | google/gemini-3.1-pro-preview | Google: Gemini 3.1 Pro Preview | 1,048,576 | text+image+file+audio+video->text | audio,file,image,text,video | text | $2.0000 | $12.0000 | - | - | - | Mandatory | 2026-02-19 |
| google | google/gemini-3.1-pro-preview:batch | Google: Gemini 3.1 Pro Preview (batch) | 1,048,576 | text+image+file+audio+video->text | audio,file,image,text,video | text | $1.0000 | $6.0000 | - | - | - | Mandatory | 2026-02-19 |
| google | google/gemini-3.1-pro-preview-customtools | Google: Gemini 3.1 Pro Preview Custom Tools | 1,048,576 | text+image+file+audio+video->text | text,audio,image,video,file | text | $2.0000 | $12.0000 | - | - | - | Mandatory | 2026-02-26 |
| google | google/gemini-3.5-flash | Google: Gemini 3.5 Flash | 1,048,576 | text+image+file+audio+video->text | text,image,video,file,audio | text | $1.5000 | $9.0000 | - | - | - | Mandatory | 2026-05-19 |
| google | google/gemini-3.5-flash:batch | Google: Gemini 3.5 Flash (batch) | 1,048,576 | text+image+file+audio+video->text | text,image,video,file,audio | text | $0.7500 | $4.5000 | - | - | - | Mandatory | 2026-05-19 |
| google | google/gemini-3.5-flash-lite | Google: Gemini 3.5 Flash Lite | 1,048,576 | text+image+file+audio+video->text | text,image,video,file,audio | text | $0.3000 | $2.5000 | 12 | - | - | Mandatory | 2026-07-21 |
| google | google/gemini-3.5-flash-lite:batch | Google: Gemini 3.5 Flash Lite (batch) | 1,048,576 | text+image+file+audio+video->text | text,image,video,file,audio | text | $0.1500 | $1.2500 | 12 | - | - | Mandatory | 2026-07-21 |
| google | google/gemini-3.6-flash | Google: Gemini 3.6 Flash | 1,048,576 | text+image+file+audio+video->text | text,image,video,file,audio | text | $0.7500 | $3.7500 | - | - | - | Mandatory | 2026-07-21 |
| google | google/gemini-3.6-flash:batch | Google: Gemini 3.6 Flash (batch) | 1,048,576 | text+image+file+audio+video->text | text,image,video,file,audio | text | $0.3750 | $1.8750 | - | - | - | Mandatory | 2026-07-21 |
| google | google/gemini-3.7-flash | Google: Gemini 3.7 Flash | 1,048,576 | text+image+file+audio+video->text | text,image,video,file,audio | text | $0.7500 | $3.7500 | - | - | - | Mandatory | 2026-08-14 |
| google | google/gemini-3.7-flash:batch | Google: Gemini 3.7 Flash (batch) | 1,048,576 | text+image+file+audio+video->text | text,image,video,file,audio | text | $0.3750 | $1.8750 | - | - | - | Mandatory | 2026-08-14 |
| google | google/gemini-3.8-flash | Google: Gemini 3.8 Flash | 1,048,576 | text+image+file+audio+video->text | text,image,video,file,audio | text | $0.8250 | $4.1250 | 31 | - | - | Mandatory | 2026-09-02 |
| google | google/gemini-3.8-flash:batch | Google: Gemini 3.8 Flash (batch) | 1,048,576 | text+image+file+audio+video->text | text,image,video,file,audio | text | $0.3750 | $1.8750 | 31 | - | - | Mandatory | 2026-09-02 |
| google | google/gemini-4-argon | Google: Gemini 4 Argon | 1,048,576 | text+image+file+audio+video->text | audio,file,image,text,video | text | $4.0000 | $20.0000 | 51 | - | - | Mandatory | 2026-10-14 |
| google | google/gemini-4-argon:batch | Google: Gemini 4 Argon (batch) | 1,048,576 | text+image+file+audio+video->text | audio,file,image,text,video | text | $2.0000 | $10.0000 | 51 | - | - | Mandatory | 2026-10-14 |
| google | google/gemini-4-carbon | Google: Gemini 4 Carbon | 1,048,576 | text+image+file+audio+video->text | audio,file,image,text,video | text | $4.0000 | $20.0000 | 60 | - | - | Mandatory | 2026-11-11 |
| google | google/gemini-4-carbon:batch | Google: Gemini 4 Carbon (batch) | 1,048,576 | text+image+file+audio+video->text | audio,file,image,text,video | text | $2.0000 | $10.0000 | 60 | - | - | Mandatory | 2026-11-11 |
| google | google/gemini-4-hydrogen | Google: Gemini 4 Hydrogen | 1,048,576 | text+image+file+audio+video->text | audio,file,image,text,video | text | $1.5000 | $7.5000 | 54 | - | - | Mandatory | 2026-11-13 |
| google | google/gemini-4-hydrogen:batch | Google: Gemini 4 Hydrogen (batch) | 1,048,576 | text+image+file+audio+video->text | audio,file,image,text,video | text | $0.7500 | $3.7500 | 54 | - | - | Mandatory | 2026-11-13 |
| google | google/gemini-4-neon | Google: Gemini 4 Neon | 1,048,576 | text+image+file+audio+video->text | audio,file,image,text,video | text | $3.0000 | $15.0000 | 62 | - | - | Mandatory | 2026-11-18 |
| google | google/gemini-4-neon:batch | Google: Gemini 4 Neon (batch) | 1,048,576 | text+image+file+audio+video->text | audio,file,image,text,video | text | $1.5000 | $7.5000 | 62 | - | - | Mandatory | 2026-11-18 |
| google | google/gemini-omni-1.1-flash | Google: Gemini Omni 1.1 Flash | 131,072 | text+image+video->text+video | text,image,video | text,video | $1.5000 | $9.0000 | - | - | - | Mandatory | 2026-11-05 |
| google | google/gemini-omni-1.2-flash | Google: Gemini Omni 1.2 Flash | 131,072 | text+image+video->text+video | text,image,video | text,video | $1.5000 | $9.0000 | - | - | - | Mandatory | 2026-11-06 |
| google | google/gemma-2-27b-it | Google: Gemma 2 27B | 8,192 | text->text | text | text | $0.6500 | $0.6500 | - | - | - | Optional | 2024-07-13 |
| google | google/gemma-3-12b-it | Google: Gemma 3 12B | 131,072 | text+image->text | text,image | text | $0.0500 | $0.1500 | - | - | - | Optional | 2025-03-14 |
| google | google/gemma-3-27b-it | Google: Gemma 3 27B | 131,072 | text+image->text | text,image | text | $0.0800 | $0.1600 | - | - | - | Optional | 2025-03-12 |
| google | google/gemma-3-4b-it | Google: Gemma 3 4B | 131,072 | text+image->text | text,image | text | $0.0500 | $0.1000 | - | - | - | Optional | 2025-03-14 |
| google | google/gemma-4-26b-a4b-it | Google: Gemma 4 26B A4B  | 262,144 | text+image+video->text | image,text,video | text | $0.0900 | $0.2700 | 4 | - | - | Optional | 2026-04-03 |
| google | google/gemma-4-26b-a4b-it:tee | Google: Gemma 4 26B A4B  (TEE) | 262,144 | text+image+video->text | image,text,video | text | $0.0320 | $0.1170 | 4 | - | - | Optional | 2026-04-03 |
| google | google/gemma-4-26b-a4b-it:free | Google: Gemma 4 26B A4B  (free) | 262,144 | text+image+video->text | image,text,video | text | $0.0000 | $0.0000 | 4 | - | - | Optional | 2026-04-03 |
| google | google/gemma-4-31b-it | Google: Gemma 4 31B | 262,144 | text+image+video->text | image,text,video | text | $0.2000 | $0.4000 | 4 | - | - | Optional | 2026-04-03 |
| google | google/gemma-4-31b-it:tee | Google: Gemma 4 31B (TEE) | 131,072 | text+image+video->text | image,text,video | text | $0.0960 | $0.2960 | 4 | - | - | Optional | 2026-04-03 |
| google | google/gemma-4-31b-it:free | Google: Gemma 4 31B (free) | 262,144 | text+image+video->text | image,text,video | text | $0.0000 | $0.0000 | 4 | - | - | Optional | 2026-04-03 |
| google | google/lyria-3-clip-preview | Google: Lyria 3 Clip Preview | 1,048,576 | text+image->text+audio | text,image | text,audio | $0.0000 | $0.0000 | - | - | - | Optional | 2026-03-31 |
| google | google/lyria-3-pro-preview | Google: Lyria 3 Pro Preview | 1,048,576 | text+image->text+audio | text,image | text,audio | $0.0000 | $0.0000 | - | - | - | Optional | 2026-03-31 |
| google | google/gemini-2.5-flash-image | Google: Nano Banana (Gemini 2.5 Flash Image) | 32,768 | text+image->text+image | image,text | image,text | $0.3000 | $2.5000 | - | - | - | Optional | 2025-10-08 |
| google | google/gemini-3.1-flash-image-preview | Google: Nano Banana 2 (Gemini 3.1 Flash Image Preview) | 65,536 | text+image->text+image | image,text | image,text | $0.5000 | $3.0000 | - | - | - | Default | 2026-02-26 |
| google | google/gemini-3.1-flash-image | Google: Nano Banana 2 (Gemini 3.1 Flash Image) | 131,072 | text+image->text+image | image,text | image,text | $0.5000 | $3.0000 | - | - | - | Default | 2026-06-18 |
| google | google/gemini-3.1-flash-lite-image | Google: Nano Banana 2 Lite (Gemini 3.1 Flash Lite Image) | 65,536 | text+image->text+image | image,text | image,text | $0.2500 | $1.5000 | - | - | - | Default | 2026-07-01 |
| google | google/gemini-3.1-flash-lite-image:batch | Google: Nano Banana 2 Lite (Gemini 3.1 Flash Lite Image) (batch) | 65,536 | text+image->text+image | image,text | image,text | $0.1250 | $0.7500 | - | - | - | Default | 2026-07-01 |
| google | google/gemini-nano-banana-2.1 | Google: Nano Banana 2.1 | 65,536 | text+image->text+image | image,text | image,text | $1.5000 | $7.5000 | - | - | - | Default | 2026-10-06 |
| google | google/gemini-nano-banana-2.1:batch | Google: Nano Banana 2.1 (batch) | 65,536 | text+image->text+image | image,text | image,text | $0.7500 | $3.7500 | - | - | - | Default | 2026-10-06 |
| google | google/gemini-nano-banana-3 | Google: Nano Banana 3 | 131,072 | text+image->text+image | image,text | image,text | $1.5000 | $7.5000 | - | - | - | Default | 2026-12-09 |
| google | google/gemini-3-pro-image-preview | Google: Nano Banana Pro (Gemini 3 Pro Image Preview) | 65,536 | text+image->text+image | image,text | image,text | $2.0000 | $12.0000 | - | - | - | Mandatory | 2025-11-20 |
| google | google/gemini-3-pro-image | Google: Nano Banana Pro (Gemini 3 Pro Image) | 131,072 | text+image->text+image | image,text | image,text | $2.0000 | $12.0000 | - | - | - | Mandatory | 2026-06-18 |
| gryphe | gryphe/mythomax-l2-13b | MythoMax 13B | 4,096 | text->text | text | text | $0.0800 | $0.1100 | - | - | - | Optional | 2023-07-02 |
| ibm-granite | ibm-granite/granite-4.2-8b | IBM: Granite 4.2 8B | 131,072 | text->text | text | text | $0.0600 | $0.1500 | - | - | - | Default | 2026-09-01 |
| inclusionai | inclusionai/ling-3.0-flash | inclusionAI: Ling 3.0 Flash | 262,144 | text->text | text | text | $0.0210 | $0.0630 | - | - | - | Default | 2026-07-23 |
| inclusionai | inclusionai/ling-3.0-flash-vl | inclusionAI: Ling 3.0 Flash VL | 131,072 | text+image+video->text | text,image,video | text | $0.0600 | $0.1800 | - | - | - | Default | 2026-09-11 |
| inclusionai | inclusionai/ling-3.1-flash | inclusionAI: Ling 3.1 Flash | 1,048,576 | text->text | text | text | $0.3000 | $0.9000 | 30 | - | - | Default | 2026-10-02 |
| inclusionai | inclusionai/ling-3.2-air | inclusionAI: Ling 3.2 Air | 262,144 | text+image->text | text,image | text | $0.5000 | $1.0000 | 23 | - | - | Default | 2026-11-25 |
| inclusionai | inclusionai/ling-3.2-flash | inclusionAI: Ling 3.2 Flash | 1,048,576 | text+image->text | text,image | text | $0.3000 | $0.9000 | 33 | - | - | Default | 2026-11-14 |
| inclusionai | inclusionai/lingsante-3.1-air-vl | inclusionAI: LingSante 3.1 Air VL | 131,072 | text+image->text | text,image | text | $0.1200 | $0.3600 | - | - | - | Default | 2026-11-26 |
| inference-net | inference-net/schematron-v2-small | Inference.net: Schematron V2 Small | 128,000 | text->text | text | text | $0.0500 | $0.2300 | - | - | - | Optional | 2026-09-12 |
| inference-net | inference-net/schematron-v2-turbo | Inference.net: Schematron V2 Turbo | 128,000 | text->text | text | text | $0.0300 | $0.1500 | - | - | - | Optional | 2026-09-12 |
| kt | kt/midm-k-3.0-pro | KT: Mi:dm K 3.0 Pro | 261,795 | text->text | text | text | $0.2000 | $0.8000 | 11 | - | - | Optional | 2026-11-06 |
| liquid | liquid/lfm-2.5-24b-a2b | LiquidAI: LFM2.5-24B-A2B | 128,000 | text->text | text | text | $0.0500 | $0.7000 | - | - | - | Mandatory | 2026-10-14 |
| liquid | liquid/lfm-3-1.7b | LiquidAI: LFM3-1.7B | 262,144 | text->text | text | text | $0.0800 | $0.2000 | 6 | - | - | Mandatory | 2026-11-07 |
| liquid | liquid/lfm-3-1.7b:free | LiquidAI: LFM3-1.7B (free) | 262,144 | text->text | text | text | $0.0000 | $0.0000 | 6 | - | - | Mandatory | 2026-11-07 |
| meta | meta/muse-ember | Meta: Muse Ember | 1,048,576 | text+image+file+audio+video->text | text,image,video,file,audio | text | $0.1000 | $0.5000 | 36 | - | - | Mandatory | 2026-11-10 |
| meta | meta/muse-ember-1.1:free | Meta: Muse Ember 1.1 (free) | 1,048,576 | text+image+file+audio+video->text | text,image,video,file,audio | text | $0.0000 | $0.0000 | - | - | - | Mandatory | 2026-12-08 |
| meta | meta/muse-glimmer-30b | Meta: Muse Glimmer 30B | 131,072 | text+image->text | text,image | text | $0.3000 | $1.2000 | 6 | - | - | Mandatory | 2026-08-10 |
| meta | meta/muse-glimmer-30b:batch | Meta: Muse Glimmer 30B (batch) | 131,072 | text+image->text | text,image | text | $0.2400 | $0.9600 | 6 | - | - | Mandatory | 2026-08-10 |
| meta | meta/muse-spark-1.1 | Meta: Muse Spark 1.1 | 1,048,576 | text+image+file+video->text | text,image,video,file | text | $1.2500 | $4.2500 | - | - | - | Mandatory | 2026-07-16 |
| meta | meta/muse-spark-1.2 | Meta: Muse Spark 1.2 | 1,048,576 | text+image+file+video->text | text,image,video,file | text | $1.2500 | $4.2500 | - | - | - | Mandatory | 2026-08-06 |
| meta | meta/muse-spark-1.2-contributor | Meta: Muse Spark 1.2 Contributor | 1,048,576 | text+image+file+video->text | text,image,video,file | text | $0.1000 | $0.2000 | - | - | - | Mandatory | 2026-08-22 |
| meta | meta/muse-spark-1.3 | Meta: Muse Spark 1.3 | 1,048,576 | text+image+file+video->text | text,image,video,file | text | $1.2500 | $4.2500 | 37 | - | - | Mandatory | 2026-09-03 |
| meta | meta/muse-spark-1.3-contributor | Meta: Muse Spark 1.3 Contributor | 1,048,576 | text+image+file+video->text | text,image,video,file | text | $0.1000 | $0.2000 | - | - | - | Mandatory | 2026-09-03 |
| meta | meta/muse-spark-open | Meta: Muse Spark Open | 1,048,576 | text+image+file+audio+video->text | text,image,video,file,audio | text | $1.2500 | $4.2500 | 25 | - | - | Mandatory | 2026-10-16 |
| meta | meta/muse-wonder | Meta: Muse Wonder | 1,048,576 | text+image+file+audio+video->text | text,image,video,file,audio | text | $4.0000 | $20.0000 | 44 | - | - | Mandatory | 2026-10-12 |
| meta-llama | meta-llama/llama-3.1-70b-instruct | Meta: Llama 3.1 70B Instruct | 131,072 | text->text | text | text | $0.7200 | $0.7200 | - | - | - | Optional | 2024-07-23 |
| meta-llama | meta-llama/llama-3.1-8b-instruct | Meta: Llama 3.1 8B Instruct | 131,072 | text->text | text | text | $0.0500 | $0.0800 | - | - | - | Optional | 2024-07-23 |
| meta-llama | meta-llama/llama-3.2-3b-instruct | Meta: Llama 3.2 3B Instruct | 131,072 | text->text | text | text | $0.0500 | $0.3300 | - | - | - | Optional | 2024-09-25 |
| meta-llama | meta-llama/llama-3.3-70b-instruct | Meta: Llama 3.3 70B Instruct | 131,072 | text->text | text | text | $0.5900 | $0.7900 | - | - | - | Optional | 2024-12-07 |
| meta-llama | meta-llama/llama-4-maverick | Meta: Llama 4 Maverick | 524,288 | text+image->text | text,image | text | $0.3500 | $1.0000 | - | - | - | Optional | 2025-04-06 |
| meta-llama | meta-llama/llama-4-scout | Meta: Llama 4 Scout | 1,310,720 | text+image->text | text,image | text | $0.1000 | $0.3000 | - | - | - | Optional | 2025-04-06 |
| meta-llama | meta-llama/llama-guard-4-12b | Meta: Llama Guard 4 12B | 163,840 | text+image->text | image,text | text | $0.1800 | $0.1800 | - | - | - | Optional | 2025-04-30 |
| microsoft | microsoft/phi-4 | Microsoft: Phi 4 | 16,384 | text->text | text | text | $0.0700 | $0.1400 | - | - | - | Optional | 2025-01-10 |
| minimax | minimax/minimax-m2.5 | MiniMax: MiniMax M2.5 | 65,536 | text->text | text | text | $0.3000 | $1.2000 | - | - | - | Mandatory | 2026-02-12 |
| minimax | minimax/minimax-m2.7 | MiniMax: MiniMax M2.7 | 196,608 | text->text | text | text | $0.6000 | $1.8000 | - | - | - | Mandatory | 2026-03-18 |
| minimax | minimax/minimax-m3 | MiniMax: MiniMax M3 | 1,048,576 | text+image+video->text | text,image,video | text | $0.3000 | $1.2000 | 19 | - | - | Optional | 2026-06-01 |
| minimax | minimax/minimax-m3:batch | MiniMax: MiniMax M3 (batch) | 524,288 | text+image+video->text | text,image,video | text | $0.2240 | $0.8800 | 19 | - | - | Optional | 2026-06-01 |
| minimax | minimax/minimax-m3.1-flash | MiniMax: MiniMax M3.1 Flash | 1,048,576 | text+image+video->text | text,image,video | text | $0.1500 | $0.6000 | 29 | - | - | Mandatory | 2026-10-19 |
| minimax | minimax/minimax-m4 | MiniMax: MiniMax M4 | 1,000,000 | text+image+video->text | text,image,video | text | $0.8000 | $3.1000 | 47 | - | - | Mandatory | 2026-12-03 |
| mistralai | mistralai/codestral-2508 | Mistral: Codestral 2508 | 256,000 | text+file->text | text,file | text | $0.3000 | $0.9000 | - | - | - | Optional | 2025-08-02 |
| mistralai | mistralai/codestral-2508:batch | Mistral: Codestral 2508 (batch) | 256,000 | text+file->text | text,file | text | $0.1500 | $0.4500 | - | - | - | Optional | 2025-08-02 |
| mistralai | mistralai/ministral-14b-2512 | Mistral: Ministral 3 14B 2512 | 262,144 | text+image->text | text,image | text | $0.2000 | $0.2000 | - | - | - | Optional | 2025-12-02 |
| mistralai | mistralai/ministral-3b-2512 | Mistral: Ministral 3 3B 2512 | 131,072 | text+image->text | text,image | text | $0.1000 | $0.1000 | - | - | - | Optional | 2025-12-02 |
| mistralai | mistralai/ministral-8b-2512 | Mistral: Ministral 3 8B 2512 | 262,144 | text+image->text | text,image | text | $0.1500 | $0.1500 | - | - | - | Optional | 2025-12-02 |
| mistralai | mistralai/ministral-8b-2512:batch | Mistral: Ministral 3 8B 2512 (batch) | 262,144 | text+image->text | text,image | text | $0.0750 | $0.0750 | - | - | - | Optional | 2025-12-02 |
| mistralai | mistralai/mistral-large-2512 | Mistral: Mistral Large 3 2512 | 262,144 | text+image+file->text | text,image,file | text | $0.5000 | $1.5000 | - | - | - | Optional | 2025-12-02 |
| mistralai | mistralai/mistral-large-2512:batch | Mistral: Mistral Large 3 2512 (batch) | 262,144 | text+image+file->text | text,image,file | text | $0.2500 | $0.7500 | - | - | - | Optional | 2025-12-02 |
| mistralai | mistralai/mistral-large-4-0 | Mistral: Mistral Large 4 | 1,048,576 | text+image->text | text,image | text | $0.7000 | $2.1000 | 26 | - | - | Default | 2026-10-06 |
| mistralai | mistralai/mistral-medium-3-5 | Mistral: Mistral Medium 3.5 | 262,144 | text+image+file->text | text,image,file | text | $1.5000 | $7.5000 | 5 | - | - | Optional | 2026-05-01 |
| mistralai | mistralai/mistral-medium-3-5:batch | Mistral: Mistral Medium 3.5 (batch) | 262,144 | text+image+file->text | text,image,file | text | $0.7500 | $3.7500 | 5 | - | - | Optional | 2026-05-01 |
| mistralai | mistralai/mistral-nemo | Mistral: Mistral Nemo | 131,072 | text->text | text | text | $0.0290 | $0.0300 | - | - | - | Optional | 2024-07-19 |
| mistralai | mistralai/mistral-small-24b-instruct-2501 | Mistral: Mistral Small 3 | 32,768 | text->text | text | text | $0.0500 | $0.0800 | - | - | - | Optional | 2025-01-31 |
| mistralai | mistralai/mistral-small-3.1-24b-instruct | Mistral: Mistral Small 3.1 24B | 128,000 | text+image->text | text,image | text | $0.3510 | $0.5550 | - | - | - | Optional | 2025-03-18 |
| mistralai | mistralai/mistral-small-3.2-24b-instruct | Mistral: Mistral Small 3.2 24B | 131,072 | text+image->text | image,text | text | $0.0750 | $0.2000 | - | - | - | Optional | 2025-06-21 |
| mistralai | mistralai/mistral-small-2603 | Mistral: Mistral Small 4 | 262,144 | text+image->text | text,image | text | $0.1500 | $0.6000 | 4 | - | - | Optional | 2026-03-17 |
| mistralai | mistralai/mistral-small-2603:batch | Mistral: Mistral Small 4 (batch) | 262,144 | text+image->text | text,image | text | $0.0750 | $0.3000 | 4 | - | - | Optional | 2026-03-17 |
| mistralai | mistralai/pixtral-large-2502 | Mistral: Pixtral Large 2502 | 128,000 | text+image->text | text,image | text | $2.0000 | $6.0000 | - | - | - | Optional | 2026-11-20 |
| mistralai | mistralai/voxtral-small-24b-2507 | Mistral: Voxtral Small 24B 2507 | 32,768 | text+file+audio->text | text,audio,file | text | $0.1000 | $0.3000 | - | - | - | Optional | 2025-10-30 |
| moonshotai | moonshotai/kimi-k2.5 | MoonshotAI: Kimi K2.5 | 262,144 | text+image->text | text,image | text | $0.5000 | $2.5000 | - | - | - | Default | 2026-01-27 |
| moonshotai | moonshotai/kimi-k2.6 | MoonshotAI: Kimi K2.6 | 262,144 | text+image->text | text,image | text | $0.9500 | $4.0000 | - | - | - | Default | 2026-04-20 |
| moonshotai | moonshotai/kimi-k2.7-code | MoonshotAI: Kimi K2.7 Code | 262,144 | text+image->text | text,image | text | $0.6300 | $3.5000 | - | - | - | Mandatory | 2026-06-12 |
| moonshotai | moonshotai/kimi-k3 | MoonshotAI: Kimi K3 | 1,048,576 | text+image+video->text | text,image,video | text | $0.1920 | $15.9000 | 17 | - | - | Default | 2026-07-16 |
| moonshotai | moonshotai/kimi-k3:batch | MoonshotAI: Kimi K3 (batch) | 1,048,576 | text+image+video->text | text,image,video | text | $2.2800 | $11.4000 | 17 | - | - | Default | 2026-07-16 |
| moonshotai | moonshotai/kimi-k3.1-pro | MoonshotAI: Kimi K3.1 Pro | 1,048,576 | text+image+video->text | text,image,video | text | $0.2530 | $8.1000 | 47 | - | - | Default | 2026-10-24 |
| moonshotai | moonshotai/kimi-k3.1-pro:batch | MoonshotAI: Kimi K3.1 Pro (batch) | 1,048,576 | text+image+video->text | text,image,video | text | $0.3720 | $5.5830 | 47 | - | - | Default | 2026-10-24 |
| morph | morph/morph-v3-fast | Morph: Morph V3 Fast | 262,144 | text->text | text | text | $0.8000 | $1.2000 | - | - | - | Optional | 2025-07-08 |
| morph | morph/morph-v3-fast:batch | Morph: Morph V3 Fast (batch) | 81,920 | text->text | text | text | $0.4000 | $0.6000 | - | - | - | Optional | 2025-07-08 |
| morph | morph/morph-v3-large | Morph: Morph V3 Large | 262,144 | text->text | text | text | $0.9000 | $1.9000 | - | - | - | Optional | 2025-07-08 |
| morph | morph/morph-v3-large:batch | Morph: Morph V3 Large (batch) | 262,144 | text->text | text | text | $0.4500 | $0.9500 | - | - | - | Optional | 2025-07-08 |
| motif-technologies | motif-technologies/motif-3 | Motif Technologies: Motif 3 | 262,144 | text->text | text | text | $0.3000 | $1.2000 | - | - | - | Optional | 2026-11-03 |
| nousresearch | nousresearch/hermes-4-405b | Nous: Hermes 4 405B | 131,072 | text->text | text | text | $1.0000 | $3.0000 | - | - | - | Optional | 2025-08-27 |
| nvidia | nvidia/nemotron-3-nano-30b-a3b | NVIDIA: Nemotron 3 Nano 30B A3B | 262,144 | text->text | text | text | $0.0600 | $0.2400 | - | - | - | Optional | 2025-12-15 |
| nvidia | nvidia/nemotron-3-nano-omni-30b-a3b-reasoning:free | NVIDIA: Nemotron 3 Nano Omni (free) | 256,000 | text+image+audio+video->text | text,audio,image,video | text | $0.0000 | $0.0000 | - | - | - | Default | 2026-04-29 |
| nvidia | nvidia/nemotron-3-super-120b-a12b | NVIDIA: Nemotron 3 Super | 262,144 | text->text | text | text | $0.0750 | $0.4000 | - | - | - | Default | 2026-03-12 |
| nvidia | nvidia/nemotron-3-ultra-550b-a55b | NVIDIA: Nemotron 3 Ultra | 262,144 | text->text | text | text | $0.3000 | $1.2000 | 12 | - | - | Default | 2026-06-04 |
| nvidia | nvidia/nemotron-3-ultra-550b-a55b:free | NVIDIA: Nemotron 3 Ultra (free) | 1,000,000 | text->text | text | text | $0.0000 | $0.0000 | 12 | - | - | Default | 2026-06-04 |
| nvidia | nvidia/nemotron-3.5-lightning | NVIDIA: Nemotron 3.5 Lightning | 1,048,576 | text->text | text | text | $0.0250 | $0.1000 | 6 | - | - | Optional | 2026-08-11 |
| nvidia | nvidia/nemotron-3.5-lightning:free | NVIDIA: Nemotron 3.5 Lightning (free) | 1,000,000 | text->text | text | text | $0.0000 | $0.0000 | 6 | - | - | Optional | 2026-08-11 |
| nvidia | nvidia/nemotron-3.5-super-vl | NVIDIA: Nemotron 3.5 Super VL | 1,048,576 | text+image+video->text | text,image,video | text | $0.1500 | $0.4700 | 14 | - | - | Optional | 2026-10-15 |
| nvidia | nvidia/nemotron-3.5-super-vl:free | NVIDIA: Nemotron 3.5 Super VL (free) | 1,000,000 | text+image+video->text | text,image,video | text | $0.0000 | $0.0000 | 14 | - | - | Optional | 2026-10-15 |
| nvidia | nvidia/switchyard | NVIDIA: Switchyard | 1,000,000 | text->text | text | text | $-1000000.0000 | $-1000000.0000 | - | - | - | Optional | 2026-09-22 |
| openai | openai/gpt-audio | OpenAI: GPT Audio | 128,000 | text+audio->text+audio | text,audio | text,audio | $2.5000 | $10.0000 | - | - | - | Optional | 2026-01-20 |
| openai | openai/gpt-audio-mini | OpenAI: GPT Audio Mini | 128,000 | text+audio->text+audio | text,audio | text,audio | $0.6000 | $2.4000 | - | - | - | Optional | 2026-01-20 |
| openai | openai/gpt-chat-latest | OpenAI: GPT Chat Latest | 400,000 | text+image+file->text | text,image,file | text | $5.0000 | $30.0000 | - | - | - | Optional | 2026-05-06 |
| openai | openai/gpt-4.1 | OpenAI: GPT-4.1 | 1,047,576 | text+image+file->text | image,text,file | text | $2.0000 | $8.0000 | - | - | - | Optional | 2025-04-15 |
| openai | openai/gpt-4.1:batch | OpenAI: GPT-4.1 (batch) | 1,047,576 | text+image+file->text | image,text,file | text | $1.0000 | $4.0000 | - | - | - | Optional | 2025-04-15 |
| openai | openai/gpt-4.1-mini | OpenAI: GPT-4.1 Mini | 1,047,576 | text+image+file->text | image,text,file | text | $0.4000 | $1.6000 | - | - | - | Optional | 2025-04-15 |
| openai | openai/gpt-4.1-mini:batch | OpenAI: GPT-4.1 Mini (batch) | 1,047,576 | text+image+file->text | image,text,file | text | $0.2000 | $0.8000 | - | - | - | Optional | 2025-04-15 |
| openai | openai/gpt-4.1-nano | OpenAI: GPT-4.1 Nano | 1,047,576 | text+image+file->text | image,text,file | text | $0.1000 | $0.4000 | - | - | - | Optional | 2025-04-15 |
| openai | openai/gpt-4o | OpenAI: GPT-4o | 128,000 | text+image+file->text | text,image,file | text | $2.5000 | $10.0000 | - | - | - | Optional | 2024-05-13 |
| openai | openai/gpt-4o-2024-05-13 | OpenAI: GPT-4o (2024-05-13) | 128,000 | text+image+file->text | text,image,file | text | $5.0000 | $15.0000 | - | - | - | Optional | 2024-05-13 |
| openai | openai/gpt-4o-2024-08-06 | OpenAI: GPT-4o (2024-08-06) | 128,000 | text+image+file->text | text,image,file | text | $2.5000 | $10.0000 | - | - | - | Optional | 2024-08-06 |
| openai | openai/gpt-4o-2024-11-20 | OpenAI: GPT-4o (2024-11-20) | 128,000 | text+image+file->text | text,image,file | text | $2.5000 | $10.0000 | - | - | - | Optional | 2024-11-21 |
| openai | openai/gpt-4o:batch | OpenAI: GPT-4o (batch) | 128,000 | text+image+file->text | text,image,file | text | $1.2500 | $5.0000 | - | - | - | Optional | 2024-05-13 |
| openai | openai/gpt-4o-mini | OpenAI: GPT-4o-mini | 128,000 | text+image+file->text | text,image,file | text | $0.1500 | $0.6000 | - | - | - | Optional | 2024-07-18 |
| openai | openai/gpt-4o-mini-2024-07-18 | OpenAI: GPT-4o-mini (2024-07-18) | 128,000 | text+image+file->text | text,image,file | text | $0.1500 | $0.6000 | - | - | - | Optional | 2024-07-18 |
| openai | openai/gpt-4o-mini:batch | OpenAI: GPT-4o-mini (batch) | 128,000 | text+image+file->text | text,image,file | text | $0.0750 | $0.3000 | - | - | - | Optional | 2024-07-18 |
| openai | openai/gpt-5 | OpenAI: GPT-5 | 400,000 | text+image+file->text | text,image,file | text | $1.2500 | $10.0000 | - | - | - | Mandatory | 2025-08-08 |
| openai | openai/gpt-5-mini | OpenAI: GPT-5 Mini | 400,000 | text+image+file->text | text,image,file | text | $0.2500 | $2.0000 | - | - | - | Mandatory | 2025-08-08 |
| openai | openai/gpt-5-nano | OpenAI: GPT-5 Nano | 400,000 | text+image+file->text | text,image,file | text | $0.0500 | $0.4000 | - | - | - | Mandatory | 2025-08-08 |
| openai | openai/gpt-5.1 | OpenAI: GPT-5.1 | 400,000 | text+image+file->text | image,text,file | text | $1.2500 | $10.0000 | - | - | - | Optional | 2025-11-14 |
| openai | openai/gpt-5.1:batch | OpenAI: GPT-5.1 (batch) | 400,000 | text+image+file->text | image,text,file | text | $0.6250 | $5.0000 | - | - | - | Optional | 2025-11-14 |
| openai | openai/gpt-5.1-codex | OpenAI: GPT-5.1-Codex | 400,000 | text+image->text | text,image | text | $1.2500 | $10.0000 | - | - | - | Mandatory | 2025-11-14 |
| openai | openai/gpt-5.1-codex-max | OpenAI: GPT-5.1-Codex-Max | 400,000 | text+image->text | text,image | text | $1.2500 | $10.0000 | - | - | - | Mandatory | 2025-12-05 |
| openai | openai/gpt-5.1-codex-mini | OpenAI: GPT-5.1-Codex-Mini | 400,000 | text+image->text | image,text | text | $0.2500 | $2.0000 | - | - | - | Mandatory | 2025-11-14 |
| openai | openai/gpt-5.2 | OpenAI: GPT-5.2 | 400,000 | text+image+file->text | file,image,text | text | $1.7500 | $14.0000 | - | - | - | Optional | 2025-12-11 |
| openai | openai/gpt-5.2:batch | OpenAI: GPT-5.2 (batch) | 400,000 | text+image+file->text | file,image,text | text | $0.8750 | $7.0000 | - | - | - | Optional | 2025-12-11 |
| openai | openai/gpt-5.2-chat | OpenAI: GPT-5.2 Chat | 128,000 | text+image+file->text | file,image,text | text | $1.7500 | $14.0000 | - | - | - | Optional | 2025-12-11 |
| openai | openai/gpt-5.2-pro | OpenAI: GPT-5.2 Pro | 400,000 | text+image+file->text | image,text,file | text | $21.0000 | $168.0000 | - | - | - | Mandatory | 2025-12-11 |
| openai | openai/gpt-5.2-pro:batch | OpenAI: GPT-5.2 Pro (batch) | 400,000 | text+image+file->text | image,text,file | text | $10.5000 | $84.0000 | - | - | - | Mandatory | 2025-12-11 |
| openai | openai/gpt-5.2-codex | OpenAI: GPT-5.2-Codex | 400,000 | text+image->text | text,image | text | $1.7500 | $14.0000 | - | - | - | Mandatory | 2026-01-15 |
| openai | openai/gpt-5.3-codex | OpenAI: GPT-5.3-Codex | 400,000 | text+image+file->text | text,image,file | text | $1.7500 | $14.0000 | - | - | - | Optional | 2026-02-25 |
| openai | openai/gpt-5.4 | OpenAI: GPT-5.4 | 1,050,000 | text+image+file->text | text,image,file | text | $2.5000 | $15.0000 | - | - | - | Optional | 2026-03-06 |
| openai | openai/gpt-5.4:batch | OpenAI: GPT-5.4 (batch) | 1,050,000 | text+image+file->text | text,image,file | text | $1.2500 | $7.5000 | - | - | - | Optional | 2026-03-06 |
| openai | openai/gpt-5.4-image-2 | OpenAI: GPT-5.4 Image 2 | 272,000 | text+image+file->text+image | image,text,file | image,text | $8.0000 | $15.0000 | - | - | - | Optional | 2026-04-22 |
| openai | openai/gpt-5.4-mini | OpenAI: GPT-5.4 Mini | 400,000 | text+image+file->text | file,image,text | text | $0.7500 | $4.5000 | - | - | - | Optional | 2026-03-17 |
| openai | openai/gpt-5.4-mini:batch | OpenAI: GPT-5.4 Mini (batch) | 400,000 | text+image+file->text | file,image,text | text | $0.3750 | $2.2500 | - | - | - | Optional | 2026-03-17 |
| openai | openai/gpt-5.4-nano | OpenAI: GPT-5.4 Nano | 400,000 | text+image+file->text | file,image,text | text | $0.2000 | $1.2500 | - | - | - | Optional | 2026-03-17 |
| openai | openai/gpt-5.4-nano:batch | OpenAI: GPT-5.4 Nano (batch) | 400,000 | text+image+file->text | file,image,text | text | $0.1000 | $0.6250 | - | - | - | Optional | 2026-03-17 |
| openai | openai/gpt-5.4-pro | OpenAI: GPT-5.4 Pro | 1,050,000 | text+image+file->text | text,image,file | text | $30.0000 | $180.0000 | - | - | - | Mandatory | 2026-03-06 |
| openai | openai/gpt-5.4-pro:batch | OpenAI: GPT-5.4 Pro (batch) | 1,050,000 | text+image+file->text | text,image,file | text | $15.0000 | $90.0000 | - | - | - | Mandatory | 2026-03-06 |
| openai | openai/gpt-5.5 | OpenAI: GPT-5.5 | 1,050,000 | text+image+file->text | file,image,text | text | $5.0000 | $30.0000 | - | - | - | Default | 2026-04-25 |
| openai | openai/gpt-5.5:batch | OpenAI: GPT-5.5 (batch) | 1,050,000 | text+image+file->text | file,image,text | text | $2.5000 | $15.0000 | - | - | - | Default | 2026-04-25 |
| openai | openai/gpt-5.5-pro | OpenAI: GPT-5.5 Pro | 1,050,000 | text+image+file->text | file,image,text | text | $30.0000 | $180.0000 | - | - | - | Mandatory | 2026-04-25 |
| openai | openai/gpt-5.5-pro:batch | OpenAI: GPT-5.5 Pro (batch) | 1,050,000 | text+image+file->text | file,image,text | text | $15.0000 | $90.0000 | - | - | - | Mandatory | 2026-04-25 |
| openai | openai/gpt-5.6-cyber | OpenAI: GPT-5.6 Cyber | 400,000 | text+image->text | text,image | text | $12.5000 | $75.0000 | - | - | - | Default | 2026-10-29 |
| openai | openai/gpt-5.6-luna | OpenAI: GPT-5.6 Luna | 1,050,000 | text+image+file->text | file,image,text | text | $0.2000 | $1.2000 | 24 | - | - | Default | 2026-07-09 |
| openai | openai/gpt-5.6-luna:batch | OpenAI: GPT-5.6 Luna (batch) | 1,050,000 | text+image+file->text | file,image,text | text | $0.1000 | $0.6000 | 24 | - | - | Default | 2026-07-09 |
| openai | openai/gpt-5.6-luna-pro | OpenAI: GPT-5.6 Luna Pro | 1,050,000 | text+image+file->text | file,image,text | text | $0.2000 | $1.2000 | - | - | - | Default | 2026-07-09 |
| openai | openai/gpt-5.6-luna-pro:batch | OpenAI: GPT-5.6 Luna Pro (batch) | 1,050,000 | text+image+file->text | file,image,text | text | $0.1000 | $0.6000 | - | - | - | Default | 2026-07-09 |
| openai | openai/gpt-5.6-sol | OpenAI: GPT-5.6 Sol | 1,050,000 | text+image+file->text | file,image,text | text | $5.5000 | $33.0000 | - | - | - | Default | 2026-07-09 |
| openai | openai/gpt-5.6-sol:batch | OpenAI: GPT-5.6 Sol (batch) | 1,050,000 | text+image+file->text | file,image,text | text | $2.5000 | $15.0000 | - | - | - | Default | 2026-07-09 |
| openai | openai/gpt-5.6-sol-pro | OpenAI: GPT-5.6 Sol Pro | 1,050,000 | text+image+file->text | file,image,text | text | $5.0000 | $30.0000 | - | - | - | Default | 2026-07-09 |
| openai | openai/gpt-5.6-sol-pro:batch | OpenAI: GPT-5.6 Sol Pro (batch) | 1,050,000 | text+image+file->text | file,image,text | text | $2.5000 | $15.0000 | - | - | - | Default | 2026-07-09 |
| openai | openai/gpt-5.6-terra | OpenAI: GPT-5.6 Terra | 1,050,000 | text+image+file->text | file,image,text | text | $2.0000 | $12.0000 | 32 | - | - | Default | 2026-07-09 |
| openai | openai/gpt-5.6-terra:batch | OpenAI: GPT-5.6 Terra (batch) | 1,050,000 | text+image+file->text | file,image,text | text | $1.0000 | $6.0000 | 32 | - | - | Default | 2026-07-09 |
| openai | openai/gpt-5.6-terra-pro | OpenAI: GPT-5.6 Terra Pro | 1,050,000 | text+image+file->text | file,image,text | text | $2.0000 | $12.0000 | - | - | - | Default | 2026-07-09 |
| openai | openai/gpt-5.6-terra-pro:batch | OpenAI: GPT-5.6 Terra Pro (batch) | 1,050,000 | text+image+file->text | file,image,text | text | $1.0000 | $6.0000 | - | - | - | Default | 2026-07-09 |
| openai | openai/gpt-6-astra | OpenAI: GPT-6 Astra | 1,050,000 | text+image+file->text | file,image,text | text | $10.0000 | $50.0000 | 57 | - | - | Mandatory | 2026-09-05 |
| openai | openai/gpt-6-astra:batch | OpenAI: GPT-6 Astra (batch) | 1,050,000 | text+image+file->text | file,image,text | text | $5.0000 | $25.0000 | 57 | - | - | Mandatory | 2026-09-05 |
| openai | openai/gpt-6-astra-pro | OpenAI: GPT-6 Astra Pro | 1,050,000 | text+image+file->text | file,image,text | text | $10.0000 | $50.0000 | - | - | - | Mandatory | 2026-09-05 |
| openai | openai/gpt-6-astra-pro:batch | OpenAI: GPT-6 Astra Pro (batch) | 1,050,000 | text+image+file->text | file,image,text | text | $5.0000 | $25.0000 | - | - | - | Mandatory | 2026-09-05 |
| openai | openai/gpt-6-luna | OpenAI: GPT-6 Luna | 1,050,000 | text+image+file->text | file,image,text | text | $0.1000 | $0.5000 | 28 | - | - | Default | 2026-09-23 |
| openai | openai/gpt-6-luna:batch | OpenAI: GPT-6 Luna (batch) | 1,050,000 | text+image+file->text | file,image,text | text | $0.0500 | $0.2500 | 28 | - | - | Default | 2026-09-23 |
| openai | openai/gpt-6-luna-pro | OpenAI: GPT-6 Luna Pro | 1,050,000 | text+image+file->text | file,image,text | text | $0.1000 | $0.5000 | - | - | - | Default | 2026-09-23 |
| openai | openai/gpt-6-luna-pro:batch | OpenAI: GPT-6 Luna Pro (batch) | 1,050,000 | text+image+file->text | file,image,text | text | $0.0500 | $0.2500 | - | - | - | Default | 2026-09-23 |
| openai | openai/gpt-6-sol | OpenAI: GPT-6 Sol | 1,050,000 | text+image+file->text | file,image,text | text | $2.0000 | $10.0000 | 44 | - | - | Default | 2026-09-23 |
| openai | openai/gpt-6-sol:batch | OpenAI: GPT-6 Sol (batch) | 1,050,000 | text+image+file->text | file,image,text | text | $1.0000 | $5.0000 | 44 | - | - | Default | 2026-09-23 |
| openai | openai/gpt-6-sol-pro | OpenAI: GPT-6 Sol Pro | 1,050,000 | text+image+file->text | file,image,text | text | $2.0000 | $10.0000 | - | - | - | Default | 2026-09-23 |
| openai | openai/gpt-6-sol-pro:batch | OpenAI: GPT-6 Sol Pro (batch) | 1,050,000 | text+image+file->text | file,image,text | text | $1.0000 | $5.0000 | - | - | - | Default | 2026-09-23 |
| openai | openai/gpt-6.1-sol | OpenAI: GPT-6.1 Sol | 1,050,000 | text+image+file->text | file,image,text | text | $2.0000 | $10.0000 | 55 | - | - | Mandatory | 2026-09-30 |
| openai | openai/gpt-6.1-sol:batch | OpenAI: GPT-6.1 Sol (batch) | 1,050,000 | text+image+file->text | file,image,text | text | $1.0000 | $5.0000 | 55 | - | - | Mandatory | 2026-09-30 |
| openai | openai/gpt-6.1-sol-pro | OpenAI: GPT-6.1 Sol Pro | 1,050,000 | text+image+file->text | file,image,text | text | $2.0000 | $10.0000 | - | - | - | Mandatory | 2026-09-30 |
| openai | openai/gpt-6.1-sol-pro:batch | OpenAI: GPT-6.1 Sol Pro (batch) | 1,050,000 | text+image+file->text | file,image,text | text | $1.0000 | $5.0000 | - | - | - | Mandatory | 2026-09-30 |
| openai | openai/gpt-6.1-terra | OpenAI: GPT-6.1 Terra | 1,050,000 | text+image+file->text | file,image,text | text | $1.0000 | $5.0000 | 51 | - | - | Default | 2026-10-27 |
| openai | openai/gpt-6.1-terra:batch | OpenAI: GPT-6.1 Terra (batch) | 1,050,000 | text+image+file->text | file,image,text | text | $0.5000 | $2.5000 | 51 | - | - | Default | 2026-10-27 |
| openai | openai/gpt-6.1-terra-pro | OpenAI: GPT-6.1 Terra Pro | 1,050,000 | text+image+file->text | file,image,text | text | $1.0000 | $5.0000 | - | - | - | Mandatory | 2026-10-27 |
| openai | openai/gpt-6.1-terra-pro:batch | OpenAI: GPT-6.1 Terra Pro (batch) | 1,050,000 | text+image+file->text | file,image,text | text | $0.5000 | $2.5000 | - | - | - | Mandatory | 2026-10-27 |
| openai | openai/gpt-6.2-astra | OpenAI: GPT-6.2 Astra | 1,050,000 | text+image+file->text | file,image,text | text | $8.0000 | $40.0000 | 62 | - | - | Mandatory | 2026-11-18 |
| openai | openai/gpt-6.2-astra:batch | OpenAI: GPT-6.2 Astra (batch) | 1,050,000 | text+image+file->text | file,image,text | text | $4.0000 | $20.0000 | 62 | - | - | Mandatory | 2026-11-18 |
| openai | openai/gpt-6.2-astra-pro | OpenAI: GPT-6.2 Astra Pro | 1,050,000 | text+image+file->text | file,image,text | text | $8.0000 | $40.0000 | - | - | - | Mandatory | 2026-11-18 |
| openai | openai/gpt-6.2-astra-pro:batch | OpenAI: GPT-6.2 Astra Pro (batch) | 1,050,000 | text+image+file->text | file,image,text | text | $4.0000 | $20.0000 | - | - | - | Mandatory | 2026-11-18 |
| openai | openai/gpt-6.2-sol | OpenAI: GPT-6.2 Sol | 1,050,000 | text+image+file->text | file,image,text | text | $2.0000 | $10.0000 | 57 | - | - | Mandatory | 2026-11-18 |
| openai | openai/gpt-6.2-sol:batch | OpenAI: GPT-6.2 Sol (batch) | 1,050,000 | text+image+file->text | file,image,text | text | $1.0000 | $5.0000 | 57 | - | - | Mandatory | 2026-11-18 |
| openai | openai/gpt-6.2-sol-pro | OpenAI: GPT-6.2 Sol Pro | 1,050,000 | text+image+file->text | file,image,text | text | $2.0000 | $10.0000 | - | - | - | Mandatory | 2026-11-18 |
| openai | openai/gpt-6.2-sol-pro:batch | OpenAI: GPT-6.2 Sol Pro (batch) | 1,050,000 | text+image+file->text | file,image,text | text | $1.0000 | $5.0000 | - | - | - | Mandatory | 2026-11-18 |
| openai | openai/gpt-oss-120b | OpenAI: gpt-oss-120b | 131,072 | text->text | text | text | $0.0900 | $0.3600 | 4 | - | - | Mandatory | 2025-08-06 |
| openai | openai/gpt-oss-120b:batch | OpenAI: gpt-oss-120b (batch) | 131,072 | text->text | text | text | $0.0296 | $0.1360 | 4 | - | - | Mandatory | 2025-08-06 |
| openai | openai/gpt-oss-20b | OpenAI: gpt-oss-20b | 131,072 | text->text | text | text | $0.0180 | $0.0900 | - | - | - | Mandatory | 2025-08-06 |
| openai | openai/gpt-oss-20b:batch | OpenAI: gpt-oss-20b (batch) | 131,072 | text->text | text | text | $0.0240 | $0.1120 | - | - | - | Mandatory | 2025-08-06 |
| openai | openai/gpt-oss-safeguard-20b | OpenAI: gpt-oss-safeguard-20b | 131,072 | text->text | text | text | $0.1700 | $0.3600 | - | - | - | Mandatory | 2025-10-29 |
| openrouter | openrouter/auto-code | Auto Code | 2,000,000 | text+image+file+audio+video->text+image | text,image,audio,file,video | text,image | $-1000000.0000 | $-1000000.0000 | - | - | - | Optional | 2026-11-05 |
| openrouter | openrouter/auto | Auto Router | 2,000,000 | text+image+file+audio+video->text+image | text,image,audio,file,video | text,image | $-1000000.0000 | $-1000000.0000 | - | - | - | Optional | 2026-11-05 |
| openrouter | openrouter/auto-beta | Auto Router (Beta) | 2,000,000 | text+image+file+audio+video->text+image | text,image,audio,file,video | text,image | $-1000000.0000 | $-1000000.0000 | - | - | - | Optional | 2026-07-18 |
| openrouter | openrouter/bodybuilder | Body Builder (beta) | 128,000 | text->text | text | text | $-1000000.0000 | $-1000000.0000 | - | - | - | Optional | 2025-12-05 |
| openrouter | openrouter/free | Free Models Router | 200,000 | text+image->text | text,image | text | $0.0000 | $0.0000 | - | - | - | Optional | 2026-02-01 |
| openrouter | openrouter/fusion | OpenRouter: Fusion | 1,000,000 | text->text | text | text | $-1000000.0000 | $-1000000.0000 | - | - | - | Optional | 2026-06-14 |
| openrouter | openrouter/pareto-code | Pareto Code Router | 2,000,000 | text->text | text | text | $-1000000.0000 | $-1000000.0000 | - | - | - | Optional | 2026-04-21 |
| particle-ai | particle-ai/particle-1 | Particle AI: Particle-1 | 1,048,576 | text+image->text | text,image | text | $0.0700 | $0.5000 | - | - | - | Default | 2026-10-29 |
| perceptron | perceptron/perceptron-mk1 | Perceptron: Perceptron Mk1 | 32,768 | text+image+video->text | text,image,video | text | $0.1500 | $1.5000 | - | - | - | Optional | 2026-05-12 |
| perceptron | perceptron/perceptron-mk1.5 | Perceptron: Perceptron Mk1.5 | 36,864 | text+image+audio+video->text | text,image,video,audio | text | $0.1500 | $1.5000 | - | - | - | Optional | 2026-09-26 |
| perplexity | perplexity/sonar | Perplexity: Sonar | 127,072 | text+image->text | text,image | text | $1.0000 | $1.0000 | - | - | - | Optional | 2025-01-28 |
| perplexity | perplexity/sonar-deep-research | Perplexity: Sonar Deep Research | 128,000 | text->text | text | text | $2.0000 | $8.0000 | - | - | - | Mandatory | 2025-03-07 |
| perplexity | perplexity/sonar-pro | Perplexity: Sonar Pro | 200,000 | text+image->text | text,image | text | $3.0000 | $15.0000 | - | - | - | Optional | 2025-03-07 |
| perplexity | perplexity/sonar-pro-search | Perplexity: Sonar Pro Search | 200,000 | text+image->text | text,image | text | $3.0000 | $15.0000 | - | - | - | Mandatory | 2025-10-31 |
| perplexity | perplexity/sonar-reasoning-pro | Perplexity: Sonar Reasoning Pro | 128,000 | text+image->text | text,image | text | $2.0000 | $8.0000 | - | - | - | Mandatory | 2025-03-07 |
| prism-ml | prism-ml/ternary-bonsai-2-27b | PrismML: Ternary Bonsai 2 27B | 262,144 | text+image->text | text,image | text | $0.0750 | $0.5000 | - | - | - | Default | 2026-09-19 |
| prism-ml | prism-ml/ternary-bonsai-2-9b | PrismML: Ternary Bonsai 2 9B | 262,144 | text+image->text | text,image | text | $0.0800 | $0.1300 | - | - | - | Default | 2026-10-16 |
| qwen | qwen/qwen-2.5-72b-instruct | Qwen2.5 72B Instruct | 32,768 | text->text | text | text | $0.3600 | $0.4000 | - | - | - | Optional | 2024-09-19 |
| qwen | qwen/qwen-2.5-coder-32b-instruct | Qwen2.5 Coder 32B Instruct | 32,768 | text->text | text | text | $0.6600 | $1.0000 | - | - | - | Optional | 2024-11-12 |
| qwen | qwen/qwen-plus | Qwen: Qwen-Plus | 1,000,000 | text->text | text | text | $0.2600 | $0.7800 | - | - | - | Optional | 2025-02-01 |
| qwen | qwen/qwen2.5-vl-72b-instruct | Qwen: Qwen2.5 VL 72B Instruct | 128,000 | text+image->text | text,image | text | $0.8000 | $1.0000 | - | - | - | Optional | 2025-02-01 |
| qwen | qwen/qwen3-14b | Qwen: Qwen3 14B | 40,960 | text->text | text | text | $0.1200 | $0.2400 | - | - | - | Optional | 2025-04-29 |
| qwen | qwen/qwen3-235b-a22b-2507 | Qwen: Qwen3 235B A22B Instruct 2507 | 262,144 | text->text | text | text | $0.0900 | $0.5500 | - | - | - | Optional | 2025-07-22 |
| qwen | qwen/qwen3-30b-a3b | Qwen: Qwen3 30B A3B | 40,960 | text->text | text | text | $0.1200 | $0.5000 | - | - | - | Default | 2025-04-29 |
| qwen | qwen/qwen3-30b-a3b-instruct-2507 | Qwen: Qwen3 30B A3B Instruct 2507 | 262,144 | text->text | text | text | $0.1000 | $0.3000 | - | - | - | Optional | 2025-07-30 |
| qwen | qwen/qwen3-32b | Qwen: Qwen3 32B | 131,072 | text->text | text | text | $0.0800 | $0.2800 | - | - | - | Optional | 2025-04-29 |
| qwen | qwen/qwen3-coder-30b-a3b-instruct | Qwen: Qwen3 Coder 30B A3B Instruct | 262,144 | text->text | text | text | $0.1500 | $0.6000 | - | - | - | Optional | 2025-07-31 |
| qwen | qwen/qwen3-coder | Qwen: Qwen3 Coder 480B A35B | 262,144 | text->text | text | text | $0.3000 | $1.0000 | - | - | - | Optional | 2025-07-23 |
| qwen | qwen/qwen3-coder-flash | Qwen: Qwen3 Coder Flash | 1,000,000 | text->text | text | text | $0.1950 | $0.9750 | - | - | - | Optional | 2025-09-17 |
| qwen | qwen/qwen3-coder-next | Qwen: Qwen3 Coder Next | 262,144 | text->text | text | text | $0.1200 | $0.8000 | - | - | - | Optional | 2026-02-04 |
| qwen | qwen/qwen3-next-80b-a3b-instruct | Qwen: Qwen3 Next 80B A3B Instruct | 262,144 | text->text | text | text | $0.0900 | $1.1000 | - | - | - | Optional | 2025-09-12 |
| qwen | qwen/qwen3-vl-235b-a22b-instruct | Qwen: Qwen3 VL 235B A22B Instruct | 262,144 | text+image->text | text,image | text | $0.2100 | $1.9000 | - | - | - | Optional | 2025-09-24 |
| qwen | qwen/qwen3-vl-30b-a3b-instruct | Qwen: Qwen3 VL 30B A3B Instruct | 262,144 | text+image->text | text,image | text | $0.1500 | $0.6000 | - | - | - | Optional | 2025-10-07 |
| qwen | qwen/qwen3-vl-8b-instruct | Qwen: Qwen3 VL 8B Instruct | 262,144 | text+image->text | image,text | text | $0.2500 | $0.7500 | - | - | - | Optional | 2025-10-15 |
| qwen | qwen/qwen3.5-397b-a17b | Qwen: Qwen3.5 397B A17B | 262,144 | text+image+video->text | text,image,video | text | $0.4500 | $3.0000 | - | - | - | Optional | 2026-02-16 |
| qwen | qwen/qwen3.5-plus-02-15 | Qwen: Qwen3.5 Plus 2026-02-15 | 1,000,000 | text+image+video->text | text,image,video | text | $0.2600 | $1.5600 | - | - | - | Optional | 2026-02-16 |
| qwen | qwen/qwen3.5-plus-20260420 | Qwen: Qwen3.5 Plus 2026-04-20 | 1,000,000 | text+image+video->text | text,image,video | text | $0.3000 | $1.8000 | - | - | - | Optional | 2026-04-27 |
| qwen | qwen/qwen3.5-122b-a10b | Qwen: Qwen3.5-122B-A10B | 262,144 | text+image+video->text | text,image,video | text | $0.2600 | $2.0800 | - | - | - | Optional | 2026-02-26 |
| qwen | qwen/qwen3.5-27b | Qwen: Qwen3.5-27B | 262,144 | text+image+video->text | text,image,video | text | $0.2600 | $2.6000 | - | - | - | Optional | 2026-02-26 |
| qwen | qwen/qwen3.5-27b:tee | Qwen: Qwen3.5-27B (TEE) | 262,144 | text+image+video->text | text,image,video | text | $0.1800 | $1.5000 | - | - | - | Optional | 2026-02-26 |
| qwen | qwen/qwen3.5-35b-a3b | Qwen: Qwen3.5-35B-A3B | 262,144 | text+image+video->text | text,image,video | text | $0.1400 | $1.0000 | - | - | - | Optional | 2026-02-26 |
| qwen | qwen/qwen3.5-9b | Qwen: Qwen3.5-9B | 262,144 | text+image+video->text | text,image,video | text | $0.0850 | $0.1250 | - | - | - | Optional | 2026-03-10 |
| qwen | qwen/qwen3.5-flash-02-23 | Qwen: Qwen3.5-Flash | 1,000,000 | text+image+video->text | text,image,video | text | $0.0650 | $0.2600 | - | - | - | Optional | 2026-02-26 |
| qwen | qwen/qwen3.6-27b | Qwen: Qwen3.6 27B | 262,144 | text+image+video->text | text,image,video | text | $0.2490 | $2.4300 | - | - | - | Default | 2026-04-27 |
| qwen | qwen/qwen3.6-27b:tee | Qwen: Qwen3.6 27B (TEE) | 262,144 | text+image+video->text | text,image,video | text | $0.2490 | $2.4300 | - | - | - | Default | 2026-04-27 |
| qwen | qwen/qwen3.6-35b-a3b | Qwen: Qwen3.6 35B A3B | 262,144 | text+image+video->text | text,image,video | text | $0.1130 | $0.8500 | - | - | - | Default | 2026-04-27 |
| qwen | qwen/qwen3.6-flash | Qwen: Qwen3.6 Flash | 1,000,000 | text+image+video->text | text,image,video | text | $0.1875 | $1.1250 | - | - | - | Optional | 2026-04-27 |
| qwen | qwen/qwen3.6-plus | Qwen: Qwen3.6 Plus | 1,000,000 | text+image+video->text | text,image,video | text | $0.3250 | $1.9500 | - | - | - | Optional | 2026-04-02 |
| qwen | qwen/qwen3.7-flash | Qwen: Qwen3.7 Flash | 1,000,000 | text+image+video->text | text,image,video | text | $0.0300 | $0.1300 | - | - | - | Default | 2026-07-28 |
| qwen | qwen/qwen3.7-max | Qwen: Qwen3.7 Max | 1,000,000 | text->text | text | text | $1.4750 | $4.4250 | - | - | - | Default | 2026-05-21 |
| qwen | qwen/qwen3.7-plus | Qwen: Qwen3.7 Plus | 1,000,000 | text+image->text | text,image | text | $0.2208 | $0.8808 | - | - | - | Default | 2026-06-03 |
| qwen | qwen/qwen3.7-plus:batch | Qwen: Qwen3.7 Plus (batch) | 262,144 | text+image->text | text,image | text | $0.2300 | $0.9200 | - | - | - | Default | 2026-06-03 |
| qwen | qwen/qwen3.8-2.4t-a95b | Qwen: Qwen3.8 2.4T A95B | 1,000,000 | text->text | text | text | $2.0000 | $6.0000 | - | - | - | Mandatory | 2026-08-13 |
| qwen | qwen/qwen3.8-27b | Qwen: Qwen3.8 27B | 1,024,000 | text+image+video->text | text,image,video | text | $0.0600 | $1.9600 | 20 | - | - | Default | 2026-08-14 |
| qwen | qwen/qwen3.8-27b:tee | Qwen: Qwen3.8 27B (TEE) | 262,144 | text+image+video->text | text,image,video | text | $0.0340 | $1.2500 | 20 | - | - | Default | 2026-08-14 |
| qwen | qwen/qwen3.8-27b:batch | Qwen: Qwen3.8 27B (batch) | 262,144 | text+image+video->text | text,image,video | text | $0.1600 | $2.0000 | 20 | - | - | Default | 2026-08-14 |
| qwen | qwen/qwen3.8-flash | Qwen: Qwen3.8 Flash | 1,000,000 | text+image+video->text | text,image,video | text | $0.1130 | $0.3820 | 28 | - | - | Default | 2026-08-27 |
| qwen | qwen/qwen3.8-max-0902 | Qwen: Qwen3.8 Max (0902) | 1,000,000 | text+image+video->text | text,image,video | text | $2.0000 | $6.0000 | 34 | - | - | Mandatory | 2026-09-04 |
| qwen | qwen/qwen3.8-max-0902:batch | Qwen: Qwen3.8 Max (0902) (batch) | 262,144 | text+image+video->text | text,image,video | text | $1.1500 | $3.4500 | 34 | - | - | Mandatory | 2026-09-04 |
| qwen | qwen/qwen3.8-max-prime | Qwen: Qwen3.8 Max Prime | 1,000,000 | text+image+video->text | text,image,video | text | $4.0000 | $12.0000 | - | - | - | Mandatory | 2026-09-24 |
| qwen | qwen/qwen3.8-omni-flash | Qwen: Qwen3.8 Omni Flash | 1,000,000 | text+image+audio+video->text | text,image,audio,video | text | $0.1500 | $0.4700 | - | - | - | Default | 2026-09-21 |
| qwen | qwen/qwen4-35b-a3b | Qwen: Qwen4 35B A3B | 1,048,576 | text+image+video->text | text,image,video | text | $0.0240 | $0.1440 | 25 | - | - | Default | 2026-12-04 |
| qwen | qwen/qwen4-35b-a3b:tee | Qwen: Qwen4 35B A3B (TEE) | 1,048,576 | text+image+video->text | text,image,video | text | $0.0390 | $0.2900 | 25 | - | - | Default | 2026-12-04 |
| qwen | qwen/qwen4-max | Qwen: Qwen4 Max | 1,000,000 | text+image+video->text | text,image,video | text | $1.4250 | $4.2750 | 43 | - | - | Default | 2026-11-16 |
| radixark | radixark/daisyrose-27b | RadixArk: DaisyRose 27B | 262,144 | text+image->text | text,image | text | $0.1500 | $1.8750 | - | - | - | Default | 2026-11-21 |
| recursive | recursive/flint-v1.1:free | Recursive: Flint 1.1 (free) | 262,144 | text->text | text | text | $0.0000 | $0.0000 | - | - | - | Mandatory | 2026-12-03 |
| reflection | reflection/beam-1.0-501b-a23b | Reflection: Beam 1.0 501B A23B | 1,048,576 | text->text | text | text | $0.3000 | $1.0000 | 18 | - | - | Mandatory | 2026-10-16 |
| rekaai | rekaai/reka-edge | Reka Edge | 16,384 | text+image+video->text | image,text,video | text | $0.1000 | $0.1000 | - | - | - | Optional | 2026-03-21 |
| rekaai | rekaai/reka-flash-3 | Reka Flash 3 | 65,536 | text->text | text | text | $0.1000 | $0.2000 | - | - | - | Mandatory | 2025-03-13 |
| relace | relace/relace-apply-3 | Relace: Relace Apply 3 | 256,000 | text->text | text | text | $0.8500 | $1.2500 | - | - | - | Optional | 2025-09-26 |
| relace | relace/relace-search | Relace: Relace Search | 256,000 | text->text | text | text | $1.0000 | $3.0000 | - | - | - | Optional | 2025-12-09 |
| ricursiveai | ricursiveai/ripple-65b-preview | Ricursive: Ripple 65B Preview | 131,072 | text->text | text | text | $0.2000 | $0.6000 | - | - | - | Optional | 2026-11-05 |
| sakana | sakana/fugu-max | Sakana: Fugu Max | 1,000,000 | text+image+file->text | text,image,file | text | $2.0000 | $6.0000 | - | - | - | Mandatory | 2026-09-11 |
| sakana | sakana/fugu-ultra | Sakana: Fugu Ultra | 1,000,000 | text+image->text | text,image | text | $5.0000 | $30.0000 | - | - | - | Mandatory | 2026-06-24 |
| sakana | sakana/fugu-ultra-v2 | Sakana: Fugu Ultra v2 | 1,000,000 | text+image+file->text | text,image,file | text | $5.0000 | $30.0000 | - | - | - | Mandatory | 2026-09-11 |
| sakana | sakana/sakana-namazu | Sakana: Sakana Namazu | 262,144 | text+image+file->text | text,image,file | text | $1.9000 | $6.0000 | - | - | - | Default | 2026-08-11 |
| sao10k | sao10k/l3-lunaris-8b | Sao10K: Llama 3 8B Lunaris | 8,192 | text->text | text | text | $0.0400 | $0.0500 | - | - | - | Optional | 2024-08-13 |
| scaledown | scaledown/extract | ScaleDown: Extract | 1,000,000 | text+image+file->text | text,image,file | text | $0.0400 | $0.0000 | - | - | - | Optional | 2026-10-13 |
| scaledown | scaledown/summarize | ScaleDown: Summarize | 1,000,000 | text+image+file->text | text,image,file | text | $0.0400 | $0.0000 | - | - | - | Optional | 2026-10-13 |
| scaledown | scaledown/toolcall:free | ScaleDown: Toolcall (free) | 1,000,000 | text->text | text | text | $0.0000 | $0.0000 | - | - | - | Optional | 2026-12-01 |
| stepfun | stepfun/step-3.7-flash | StepFun: Step 3.7 Flash | 256,000 | text+image+video->text | text,image,video | text | $0.2000 | $1.1500 | - | - | - | Mandatory | 2026-05-29 |
| stepfun | stepfun/step-5 | StepFun: Step 5 | 1,048,576 | text+image+video->text | text,image,video | text | $1.0000 | $2.7000 | 40 | - | - | Mandatory | 2026-11-30 |
| tencent | tencent/hy-mt2-1.8b | Tencent: Hy-MT2-1.8B | 8,192 | text->text | text | text | $0.0440 | $0.1770 | - | - | - | Optional | 2026-08-20 |
| tencent | tencent/hy-mt2-30b-a3b | Tencent: Hy-MT2-30B-A3B | 8,192 | text->text | text | text | $0.0740 | $0.2950 | - | - | - | Optional | 2026-08-20 |
| tencent | tencent/hy-mt2-7b | Tencent: Hy-MT2-7B | 8,192 | text->text | text | text | $0.0740 | $0.2950 | - | - | - | Optional | 2026-08-19 |
| tencent | tencent/hy4 | Tencent: Hy4 | 1,048,576 | text+image->text | text,image | text | $0.4170 | $1.2505 | 35 | - | - | Default | 2026-11-04 |
| tencent | tencent/hy4-flash | Tencent: Hy4 flash | 1,048,576 | text+image->text | text,image | text | $0.0700 | $0.2810 | 24 | - | - | Default | 2026-11-16 |
| thedrummer | thedrummer/cydonia-24b-v4.1 | TheDrummer: Cydonia 24B V4.1 | 131,072 | text->text | text | text | $0.3000 | $0.5000 | - | - | - | Optional | 2025-09-27 |
| thedrummer | thedrummer/skyfall-36b-v2 | TheDrummer: Skyfall 36B V2 | 32,768 | text->text | text | text | $0.5500 | $0.8000 | - | - | - | Optional | 2025-03-11 |
| thedrummer | thedrummer/unslopnemo-12b | TheDrummer: UnslopNemo 12B | 1,024,000 | text->text | text | text | $0.4000 | $0.4000 | - | - | - | Optional | 2024-11-09 |
| thinkingmachines | thinkingmachines/inkling | Thinking Machines: Inkling | 1,048,576 | text+image+audio->text | text,image,audio | text | $1.2500 | $5.0625 | 13 | - | - | Default | 2026-07-18 |
| thinkingmachines | thinkingmachines/inkling-2-mini | Thinking Machines: Inkling 2 Mini | 1,048,576 | text+image->text | text,image | text | $0.0600 | $0.2400 | 20 | - | - | Default | 2026-11-21 |
| thinkingmachines | thinkingmachines/inkling-2-mini:tee | Thinking Machines: Inkling 2 Mini (TEE) | 262,144 | text+image->text | text,image | text | $0.0241 | $0.0965 | 20 | - | - | Default | 2026-11-21 |
| thinkingmachines | thinkingmachines/inkling-2-small | Thinking Machines: Inkling 2 Small | 1,048,576 | text+image->text | text,image | text | $0.1500 | $0.5000 | 31 | - | - | Mandatory | 2026-11-10 |
| thinkingmachines | thinkingmachines/inkling-small | Thinking Machines: Inkling Small | 524,288 | text+image+audio->text | text,image,audio | text | $0.4500 | $1.2000 | 13 | - | - | Default | 2026-07-31 |
| thinkingmachines | thinkingmachines/inkling-small:batch | Thinking Machines: Inkling Small (batch) | 524,288 | text+image+audio->text | text,image,audio | text | $0.3600 | $0.9600 | 13 | - | - | Default | 2026-07-31 |
| tngtech | tngtech/deepseek-r1t2-chimera | TNG: DeepSeek R1T2 Chimera | 131,072 | text->text | text | text | $1.0000 | $2.6250 | - | - | - | Mandatory | 2025-07-08 |
| typesafe | typesafe/jev-router | TypeSafe: Jev Router | 1,000,000 | text+image+file+audio+video->text | audio,file,image,text,video | text | $-1000000.0000 | $-1000000.0000 | - | - | - | Optional | 2026-09-26 |
| upstage | upstage/solar-mini-4-5 | Upstage: Solar Mini 4.5 | 524,288 | text->text | text | text | $0.0100 | $0.0400 | 24 | - | - | Optional | 2026-11-25 |
| upstage | upstage/solar-pro4 | Upstage: Solar Pro 4 | 524,288 | text->text | text | text | $0.1500 | $0.6000 | 14 | - | - | Optional | 2026-08-10 |
| upstage | upstage/solar-pro-4-contributor | Upstage: Solar Pro 4 Contributor | 524,288 | text->text | text | text | $0.0900 | $0.3600 | - | - | - | Optional | 2026-11-25 |
| writer | writer/palmyra-x5 | Writer: Palmyra X5 | 1,040,000 | text->text | text | text | $0.6000 | $6.0000 | - | - | - | Optional | 2026-01-21 |
| x-ai | x-ai/grok-4.20 | SpaceXSI: Grok 4.20 | 2,000,000 | text+image+file->text | text,image,file | text | $1.2500 | $2.5000 | - | - | - | Optional | 2026-04-01 |
| x-ai | x-ai/grok-4.20-multi-agent | SpaceXSI: Grok 4.20 Multi-Agent | 2,000,000 | text+image+file->text | text,image,file | text | $1.2500 | $2.5000 | - | - | - | Mandatory | 2026-04-01 |
| x-ai | x-ai/grok-4.3 | SpaceXSI: Grok 4.3 | 1,000,000 | text+image+file->text | text,image,file | text | $1.2500 | $2.5000 | - | - | - | Default | 2026-05-01 |
| x-ai | x-ai/grok-4.3:batch | SpaceXSI: Grok 4.3 (batch) | 1,000,000 | text+image+file->text | text,image,file | text | $1.0000 | $2.0000 | - | - | - | Default | 2026-05-01 |
| x-ai | x-ai/grok-4.5 | SpaceXSI: Grok 4.5 | 500,000 | text+image+file->text | text,image,file | text | $2.0000 | $6.0000 | - | - | - | Mandatory | 2026-07-08 |
| x-ai | x-ai/grok-4.6 | SpaceXSI: Grok 4.6 | 500,000 | text+image+file->text | text,image,file | text | $2.0000 | $6.0000 | 31 | - | - | Mandatory | 2026-08-12 |
| x-ai | x-ai/grok-4.6:batch | SpaceXSI: Grok 4.6 (batch) | 500,000 | text+image+file->text | text,image,file | text | $1.6000 | $4.8000 | 31 | - | - | Mandatory | 2026-08-12 |
| x-ai | x-ai/grok-4.7 | SpaceXSI: Grok 4.7 | 500,000 | text+image+file->text | text,image,file | text | $2.0000 | $6.0000 | 35 | - | - | Mandatory | 2026-09-22 |
| x-ai | x-ai/grok-4.7:batch | SpaceXSI: Grok 4.7 (batch) | 500,000 | text+image+file->text | text,image,file | text | $1.6000 | $4.8000 | 35 | - | - | Mandatory | 2026-09-22 |
| xiaomi | xiaomi/mimo-v2.6-flash | Xiaomi: MiMo-V2.6-Flash | 1,048,576 | text+image+audio+video->text | text,image,video,audio | text | $0.1400 | $0.2800 | 27 | - | - | Optional | 2026-09-22 |
| xiaomi | xiaomi/mimo-v2.6-flash-mopd | Xiaomi: MiMo-V2.6-Flash-MOPD | 1,048,576 | text+image+audio+video->text | text,image,video,audio | text | $0.5000 | $1.0000 | - | - | - | Optional | 2026-11-24 |
| xiaomi | xiaomi/mimo-v2.6-pro | Xiaomi: MiMo-V2.6-Pro | 1,048,576 | text+image+audio+video->text | text,image,video,audio | text | $0.4350 | $0.8700 | 30 | - | - | Optional | 2026-09-22 |
| xiaomi | xiaomi/mimo-v2.6-pro-ultraspeed | Xiaomi: MiMo-V2.6-Pro-UltraSpeed | 1,048,576 | text+image+audio+video->text | text,image,video,audio | text | $4.3500 | $8.7000 | - | - | - | Optional | 2026-09-22 |
| z-ai | z-ai/glm-4.5 | Z.ai: GLM 4.5 | 131,072 | text->text | text | text | $0.6000 | $2.2000 | - | - | - | Optional | 2025-07-26 |
| z-ai | z-ai/glm-4.5-air | Z.ai: GLM 4.5 Air | 131,072 | text->text | text | text | $0.2000 | $1.1000 | - | - | - | Optional | 2025-07-26 |
| z-ai | z-ai/glm-4.5v | Z.ai: GLM 4.5V | 65,536 | text+image->text | text,image | text | $0.6000 | $1.8000 | - | - | - | Optional | 2025-08-11 |
| z-ai | z-ai/glm-4.6 | Z.ai: GLM 4.6 | 202,752 | text->text | text | text | $0.5000 | $2.0000 | - | - | - | Optional | 2025-09-30 |
| z-ai | z-ai/glm-4.6v | Z.ai: GLM 4.6V | 131,072 | text+image+video->text | image,text,video | text | $0.3000 | $0.9000 | - | - | - | Optional | 2025-12-08 |
| z-ai | z-ai/glm-4.7 | Z.ai: GLM 4.7 | 202,752 | text->text | text | text | $0.4000 | $1.7500 | - | - | - | Default | 2025-12-22 |
| z-ai | z-ai/glm-4.7-flash | Z.ai: GLM 4.7 Flash | 131,072 | text->text | text | text | $0.0605 | $0.4000 | - | - | - | Default | 2026-01-19 |
| z-ai | z-ai/glm-5 | Z.ai: GLM 5 | 204,800 | text->text | text | text | $1.0000 | $3.2000 | - | - | - | Default | 2026-02-12 |
| z-ai | z-ai/glm-5-turbo | Z.ai: GLM 5 Turbo | 202,752 | text->text | text | text | $1.2000 | $4.0000 | - | - | - | Default | 2026-03-15 |
| z-ai | z-ai/glm-5.1 | Z.ai: GLM 5.1 | 204,800 | text->text | text | text | $0.9394 | $2.9524 | - | - | - | Default | 2026-04-08 |
| z-ai | z-ai/glm-5.1:tee | Z.ai: GLM 5.1 (TEE) | 202,752 | text->text | text | text | $0.9400 | $2.9500 | - | - | - | Default | 2026-04-08 |
| z-ai | z-ai/glm-5.2 | Z.ai: GLM 5.2 | 1,048,576 | text->text | text | text | $0.0070 | $5.8000 | - | - | - | Default | 2026-06-17 |
| z-ai | z-ai/glm-5.3 | Z.ai: GLM 5.3 | 1,048,576 | text->text | text | text | $0.0697 | $1.4000 | 32 | - | - | Mandatory | 2026-08-19 |
| z-ai | z-ai/glm-5.3:batch | Z.ai: GLM 5.3 (batch) | 1,048,576 | text->text | text | text | $0.2800 | $1.2490 | 32 | - | - | Mandatory | 2026-08-19 |
| z-ai | z-ai/glm-5.3-flash | Z.ai: GLM 5.3 Flash | 1,048,576 | text+image+video->text | text,image,video | text | $0.1050 | $0.3400 | 28 | - | - | Mandatory | 2026-08-26 |
| z-ai | z-ai/glm-5.3-flash:tee | Z.ai: GLM 5.3 Flash (TEE) | 1,048,576 | text+image+video->text | text,image,video | text | $0.0800 | $0.5000 | 28 | - | - | Mandatory | 2026-08-26 |
| z-ai | z-ai/glm-5.3-flash:batch | Z.ai: GLM 5.3 Flash (batch) | 1,048,576 | text+image+video->text | text,image,video | text | $0.0230 | $0.0680 | 28 | - | - | Mandatory | 2026-08-26 |
| z-ai | z-ai/glm-5.3-flashx | Z.ai: GLM 5.3 FlashX | 1,048,576 | text+image+video->text | text,image,video | text | $0.3700 | $1.2500 | - | - | - | Mandatory | 2026-09-18 |
| z-ai | z-ai/glm-5.3-flashx-legal | Z.ai: GLM 5.3 FlashX Legal | 1,048,576 | text+image+video->text | text,image,video | text | $0.3700 | $1.2500 | - | - | - | Mandatory | 2026-11-02 |
| z-ai | z-ai/glm-5.3-prime | Z.ai: GLM 5.3 Prime | 1,000,000 | text->text | text | text | $1.6800 | $5.2800 | - | - | - | Mandatory | 2026-09-24 |
| z-ai | z-ai/glm-5.4 | Z.ai: GLM 5.4 | 1,048,576 | text+image+video->text | text,image,video | text | $1.4000 | $4.4000 | 42 | - | - | Mandatory | 2026-12-02 |
| z-ai | z-ai/glm-5v-turbo | Z.ai: GLM 5V Turbo | 202,752 | text+image+video->text | image,text,video | text | $1.2000 | $4.0000 | - | - | - | Default | 2026-04-02 |
| ~anthropic | ~anthropic/claude-fable-latest | Anthropic: Claude Fable Latest | 1,000,000 | text+image+file->text | text,image,file | text | $8.0000 | $40.0000 | - | - | - | Mandatory | 2026-06-10 |
| ~anthropic | ~anthropic/claude-haiku-latest | Anthropic: Claude Haiku Latest | 1,000,000 | text+image+file->text | text,image,file | text | $0.1000 | $0.5000 | - | - | - | Optional | 2026-04-28 |
| ~anthropic | ~anthropic/claude-opus-latest | Anthropic: Claude Opus Latest | 1,000,000 | text+image+file->text | text,image,file | text | $4.0000 | $20.0000 | - | - | - | Mandatory | 2026-04-22 |
| ~anthropic | ~anthropic/claude-sonnet-latest | Anthropic: Claude Sonnet Latest | 1,000,000 | text+image+file->text | text,image,file | text | $2.0000 | $10.0000 | - | - | - | Mandatory | 2026-04-28 |
| ~deepseek | ~deepseek/deepseek-flash-latest | DeepSeek: DeepSeek Flash Latest | 1,048,576 | text+image->text | text,image | text | $0.0260 | $0.2600 | - | - | - | Default | 2026-09-14 |
| ~deepseek | ~deepseek/deepseek-flash-latest:tee | DeepSeek: DeepSeek Flash Latest (TEE) | 1,048,576 | text+image->text | text,image | text | $0.3000 | $1.2000 | - | - | - | Default | 2026-09-14 |
| ~deepseek | ~deepseek/deepseek-pro-latest | DeepSeek: DeepSeek Pro Latest | 1,048,576 | text->text | text | text | $0.5491 | $1.6474 | - | - | - | Optional | 2026-09-14 |
| ~deepseek | ~deepseek/deepseek-v4-flash-latest | DeepSeek: DeepSeek V4 Flash Latest | 1,048,576 | text->text | text | text | $0.0458 | $0.2700 | - | - | - | Default | 2026-08-02 |
| ~google | ~google/gemini-carbon-latest | Google: Gemini Carbon Latest | 1,048,576 | text+image+file+audio+video->text | audio,file,image,text,video | text | $4.0000 | $20.0000 | - | - | - | Mandatory | 2026-12-01 |
| ~google | ~google/gemini-flash-latest | Google: Gemini Flash Latest | 1,048,576 | text+image+file+audio+video->text | audio,file,image,text,video | text | $1.5000 | $7.5000 | - | - | - | Mandatory | 2026-04-28 |
| ~google | ~google/gemini-hydrogen-latest | Google: Gemini Hydrogen Latest | 1,048,576 | text+image+file+audio+video->text | audio,file,image,text,video | text | $1.5000 | $7.5000 | - | - | - | Mandatory | 2026-12-01 |
| ~google | ~google/gemini-neon-latest | Google: Gemini Neon Latest | 1,048,576 | text+image+file+audio+video->text | audio,file,image,text,video | text | $3.0000 | $15.0000 | - | - | - | Mandatory | 2026-12-01 |
| ~google | ~google/gemini-pro-latest | Google: Gemini Pro Latest | 1,048,576 | text+image+file+audio+video->text | audio,file,image,text,video | text | $4.0000 | $20.0000 | - | - | - | Mandatory | 2026-04-28 |
| ~moonshotai | ~moonshotai/kimi-latest | MoonshotAI: Kimi Latest | 1,048,576 | text+image+video->text | text,image,video | text | $0.1920 | $15.9000 | - | - | - | Default | 2026-04-28 |
| ~moonshotai | ~moonshotai/kimi-pro-latest | MoonshotAI: Kimi Pro Latest | 1,048,576 | text+image+video->text | text,image,video | text | $0.2403 | $8.1523 | - | - | - | Default | 2026-11-30 |
| ~openai | ~openai/gpt-astra-latest | OpenAI: GPT Astra Latest | 1,050,000 | text+image+file->text | file,image,text | text | $8.0000 | $40.0000 | - | - | - | Mandatory | 2026-09-11 |
| ~openai | ~openai/gpt-luna-latest | OpenAI: GPT Luna Latest | 1,050,000 | text+image+file->text | file,image,text | text | $0.1000 | $0.5000 | - | - | - | Default | 2026-09-11 |
| ~openai | ~openai/gpt-mini-latest | OpenAI: GPT Mini Latest | 400,000 | text+image+file->text | file,image,text | text | $0.7500 | $4.5000 | - | - | - | Optional | 2026-04-28 |
| ~openai | ~openai/gpt-sol-latest | OpenAI: GPT Sol Latest | 1,050,000 | text+image+file->text | file,image,text | text | $2.0000 | $10.0000 | - | - | - | Mandatory | 2026-09-11 |
| ~openai | ~openai/gpt-terra-latest | OpenAI: GPT Terra Latest | 1,050,000 | text+image+file->text | file,image,text | text | $1.0000 | $5.0000 | - | - | - | Default | 2026-09-11 |
| ~recursive | ~recursive/flint-latest:free | Recursive: Flint Latest (free) | 262,144 | text->text | text | text | $0.0000 | $0.0000 | - | - | - | Mandatory | 2026-12-03 |
| ~unbiased | ~unbiased/pareto-latest | Pareto Latest | 262,144 | text+image->text | text,image | text | $-1000000.0000 | $-1000000.0000 | - | - | - | Optional | 2026-10-14 |
| ~x-ai | ~x-ai/grok-latest | xAI: Grok Latest | 500,000 | text+image+file->text | text,image,file | text | $2.0000 | $6.0000 | - | - | - | Mandatory | 2026-07-08 |
| ~z-ai | ~z-ai/glm-flash-latest | Z.ai: GLM Flash Latest | 1,048,576 | text+image+video->text | text,image,video | text | $0.0356 | $0.0784 | - | - | - | Mandatory | 2026-08-27 |
| ~z-ai | ~z-ai/glm-flash-latest:tee | Z.ai: GLM Flash Latest (TEE) | 1,048,576 | text+image+video->text | text,image,video | text | $0.0800 | $0.5000 | - | - | - | Mandatory | 2026-08-27 |
| ~z-ai | ~z-ai/glm-latest | Z.ai: GLM Latest | 1,048,576 | text+image+video->text | text,image,video | text | $1.2000 | $4.0000 | - | - | - | Mandatory | 2026-08-19 |
