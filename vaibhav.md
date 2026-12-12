# Drishti: commands to deploy from Azure Cloud Shell

Open https://portal.azure.com, click the Cloud Shell icon (`>_`) in the top bar and choose **Bash**.
Paste each block as it is. Replace only the text in `<angle brackets>`.

## Before you start

- **Push the code first.** Cloud Shell clones https://github.com/TTNS-Deployments/Drishti, so it only gets what is on
  GitHub `main`. The web app, the `Deployment/` folder and the latest pipeline changes must be pushed before step 2.
- The deployment uses the resource group `Vaibhav.Chaudhary` and the existing B2 plan `ccai-demo-gqausd-web-plan`
  (Central India). The plan itself is not changed.
- Don't save your real password in this file.

## 1. Pick the subscription

```bash
az account show --query "{subscription:name, id:id}" -o table
```

If it shows the wrong subscription:

```bash
az account set --subscription "<subscription name or id>"
```

## 2. First deployment (creates everything, about 10 to 15 minutes)

```bash
cd ~ && (git clone https://github.com/TTNS-Deployments/Drishti.git 2>/dev/null || true) && cd ~/Drishti && git pull
chmod +x Deployment/scripts/*.sh
Deployment/scripts/deploy.sh -e demo --param appPassword='Vaibhav@2026'
```

The script ends by printing the app URL and the username (`drishti`). Sign in with the password `Vaibhav@2026`.

> **Initial password only.** This repo is public, so change it right after the first deployment (see "Change the password" below).

## 3. After pushing new code (code only, a few minutes)

```bash
cd ~/Drishti && git pull && Deployment/scripts/deploy.sh -e demo --skip-infra
```

## 4. After changing the template or parameters (infrastructure and code)

```bash
cd ~/Drishti && git pull && Deployment/scripts/deploy.sh -e demo
```

The password is kept from the first run, so there's no need to pass it again.

## Useful extras

Change the password:

```bash
cd ~/Drishti && Deployment/scripts/deploy.sh -e demo --param appPassword='<new password>'
```

Use a different GPT-5.6 variant (`gpt-5.6-sol`, `gpt-5.6-terra` or `gpt-5.6-luna`), or lower the capacity if quota is short:

```bash
cd ~/Drishti && Deployment/scripts/deploy.sh -e demo --param openAiModelName=gpt-5.6-luna --param openAiCapacity=50
```

Change the default voice, expressiveness or narration density (the Voice page in the app can also change the voice):

```bash
cd ~/Drishti && Deployment/scripts/deploy.sh -e demo --param speechVoice='en-US-Andrew:DragonHDLatestNeural' --param speechHdTemperature=0.7 --param narrationDensity=0.6
```

Find the app URL again:

```bash
az webapp list -g Vaibhav.Chaudhary --query "[?starts_with(name,'drishti-demo')].{name:name, url:defaultHostName}" -o table
```

Watch the app's logs live (Ctrl+C to stop):

```bash
az webapp log tail -g Vaibhav.Chaudhary -n "$(az webapp list -g Vaibhav.Chaudhary --query "[?starts_with(name,'drishti-demo')].name | [0]" -o tsv)"
```

Check the health endpoint:

```bash
curl -s "https://$(az webapp list -g Vaibhav.Chaudhary --query "[?starts_with(name,'drishti-demo')].defaultHostName | [0]" -o tsv)/healthz"
```

## If something goes wrong

- **"GPT-5.6 not available" or a quota error:** rerun with `--param openAiCapacity=50`, or request quota for the
  model in South India in the Foundry portal.
- **"name already exists" after deleting an earlier demo:** purge the soft-deleted resources, then rerun step 2:
  `az cognitiveservices account purge -g Vaibhav.Chaudhary -l <region> -n <name>` and `az keyvault purge -n <name>`.
- **The sign-in page says "not configured":** run the "Change the password" command above.
- **A voice preview says the voice isn't offered:** pick another voice on the Voice page. HD voices need the Speech
  resource in Central India, which is what the template uses.
