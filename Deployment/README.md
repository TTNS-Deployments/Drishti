# Deployment

| File | Purpose |
|---|---|
| `ARM/azuredeploy.json` | The ARM template for every Azure resource, role assignment and app setting |
| `ARM/parameters/demo.parameters.json` | **The SKU file.** Service sizes, the GPT-5.6 variant and app limits for the demo. Copy it to add an environment (`dev`, `prod`). |
| `environments/demo.env` | Deployment variables: subscription, resource group, region, shared App Service plan |
| `scripts/deploy.sh` | Pre-flight checks, infrastructure, then code, in one command (`-e <env> [-g <rg>] [--param name=value]`) |
| `scripts/deploy_code_arm.sh` | Code deployment through the management API only: package upload with the storage key, run from package |
| `scripts/package.sh` | Builds `build/webapp.zip` (`--vendor`: every Python library included, FFmpeg via the `imageio-ffmpeg` wheel) |

> **What has been verified.** The template builds with Bicep (decompile + build). The scripts pass `bash -n` and
> `shellcheck`, and `deploy.sh` was dry-run against a fake `az` (model lookup, deployment-type and quota checks,
> plan lookup, parameters passed to ARM). `package.sh --vendor` was built and the unzipped package was started with
> gunicorn on Python 3.12 exactly as App Service runs it. The GPT-5.6 and Speech calls were checked against local
> fakes of both APIs. **No deployment to Azure has been run yet**: the demo is the first one.

## Deploy the demo (Azure Cloud Shell, Bash)

```bash
cd ~ && (git clone https://github.com/TTNS-Deployments/Drishti.git 2>/dev/null || true) && cd ~/Drishti && git pull
Deployment/scripts/deploy.sh -e demo --param appPassword='<choose a password>'
```

Rerun `Deployment/scripts/deploy.sh -e demo` after every push; it is safe to rerun. The password is stored in Key
Vault only when you pass it, so later runs without `--param appPassword` keep it. Code-only redeploys are faster:
`Deployment/scripts/deploy.sh -e demo --skip-infra`.

What `deploy.sh` does:

1. Registers any missing resource providers.
2. **GPT-5.6 pre-flight** in `openAiLocation`: finds the newest version of `openAiModelName` offered to this
   subscription, checks that `openAiDeploymentSku` is offered for it, and warns if `openAiCapacity` is more than
   the free quota. It stops before deploying anything if the model or deployment type isn't available.
3. Finds the shared plan `ccai-demo-gqausd-web-plan` (B2, Central India) and passes its ID; the plan is **never
   modified**. It stops if the plan is missing or in another region.
4. Deploys the template (`drishti-demo` deployment), then builds and deploys the code, restarts the app and waits
   for `/healthz`.

## What gets deployed

Names follow the other demos: `drishti-demo-<suffix>-<type>`, suffix = `take(uniqueString(rg, prefix, env), 6)`.

| Resource | Name | Notes |
|---|---|---|
| Web app (Linux, Python 3.12) | `drishti-demo-<suffix>-web` | On the shared B2 plan. gunicorn with **1 worker**, 4 threads (the job queue lives in that process), Always On, health check `/healthz`, system-assigned identity |
| Azure OpenAI | `drishti-demo-<suffix>-aoai` | In **South India**: GPT-5.6 is not offered in Central India. Local (key) auth disabled; the web app signs in with its managed identity (*Cognitive Services OpenAI User*) |
| Model deployment | `gpt-5.6-terra` | GlobalStandard, 100K tokens/min. Called through the Responses API (`/openai/v1/`) with a strict JSON schema |
| Speech | `drishti-demo-<suffix>-speech` | Central India, S0. Neural TTS through the REST API; its key is copied into Key Vault by the template |
| Storage | `drishtidemo<suffix>st` | Containers `jobs` (uploads, results, the showcase) and `code-packages`. The app deletes videos after `retentionDays` |
| Key Vault | `drishti-demo-<suffix>-kv` | `app-password`, `flask-secret-key`, `speech-key`, read through Key Vault references |
| Log Analytics + Application Insights | `drishti-demo-<suffix>-log` / `-appi` | 30 days, 1 GB/day cap |

## Parameters (demo)

| Parameter | demo | Options / notes |
|---|---|---|
| `openAiModelName` | `gpt-5.6-terra` | `gpt-5.6-sol` (most capable, highest cost), `gpt-5.6-terra` (balanced), `gpt-5.6-luna` (fastest, cheapest) |
| `openAiLocation` | `southindia` | Must offer GPT-5.6; the pre-flight check confirms it |
| `openAiDeploymentSku` | `GlobalStandard` | `DataZoneStandard` keeps processing inside the APAC data zone |
| `openAiCapacity` | 100 | Thousands of tokens per minute; must fit your quota |
| `openAiReasoningEffort` | `medium` | `none` … `max`. Also an app setting (`AZURE_OPENAI_REASONING_EFFORT`) for tuning without redeploying |
| `openAiImageDetail` | `high` | `low` / `high` / `auto` per frame. High for display-quality narration; `auto` is cheaper |
| `openAiMaxOutputTokens` | 8000 | Covers reasoning and narration tokens |
| `speechLocation`, `speechSku`, `speechVoice` | centralindia, S0, `en-US-Ava:DragonHDLatestNeural` | The default narrator. HD voices read the emotion from the text; the Voice page in the app can switch voice without redeploying. Speech must be in a region that offers HD voices (centralindia does) |
| `speechHdTemperature` | `0.8` | HD voices only, 0.0–1.0: higher is more expressive |
| `narrationDensity` | `0.7` | Share of each pause narration may fill, 0.3–1.0 |
| `appUsername` | `drishti` | The one account; its password is `--param appPassword=...` |
| `maxUploadMb`, `maxVideoSeconds` | 100, 600 | App Service closes requests after ~230 s, so very large uploads on slow links fail |
| `retentionDays` | 30 | 0 = keep forever; the showcase is never deleted |
| `webAppSku` | B2 | Used only if `EXISTING_PLAN_NAME` is empty in the env file (a new plan is then created) |

## Troubleshooting

- **Sign-in page says "not configured"**: set the password once with `--param appPassword=...`.
- **Deployment fails on the model deployment with a quota error**: lower `openAiCapacity` or request more quota for
  the model in South India in the Foundry portal.
- **"name already exists" for the Azure OpenAI, Speech or Key Vault resource after deleting a previous demo**:
  they are soft-deleted. Purge them: `az cognitiveservices account purge -g <rg> -l <region> -n <name>` and
  `az keyvault purge -n <name>`.
- **App errors**: Azure portal → the web app → *Log stream*, or the `AppServiceConsoleLogs` table in Log Analytics.
- **Remove the demo**: delete the `drishti-demo-*` resources and `drishtidemo*st` in the resource group (not the plan).
