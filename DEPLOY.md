# Rodar como conector remoto (Google Cloud Run)

Com `MCP_TRANSPORT=http` o servidor fala MCP por HTTP (streamable HTTP, sem estado) em `/mcp`
e exige OAuth. O OAuth é de dono único (`ava_auth.py`): na hora de conectar, o Claude abre
uma página deste servidor que pede a **senha de dono**; sem ela ninguém recebe token.
Códigos e tokens são assinados com HMAC, então o contêiner pode dormir e reiniciar sem
derrubar a conexão. Na nuvem o disco é temporário, então `download_file` e
`download_course_files` não gravam arquivos: devolvem links temporários (1 hora, assinados
com `AUTH_SECRET`) apontando para `/d/...`, que baixa o arquivo do AVA direto no navegador.
Para o Claude/Duet usar o conteúdo dos documentos, use `read_file` (texto de PDFs, DOCX, PPTX etc.) ou `read_image` (imagens e páginas de PDF escaneado); o arquivo é baixado no servidor e o conteúdo volta no resultado da ferramenta.

Segredos (nunca no repositório nem em chat):

| Variável | O que é | Onde fica |
|---|---|---|
| `AVA_TOKEN` | token do web service do AVA (gerado pelo `login.py`) | Secret Manager `ava-token` |
| `AUTH_SECRET` | chave HMAC dos tokens OAuth | Secret Manager `auth-secret` |
| `OWNER_PASSWORD` | senha que você digita ao conectar | Secret Manager `owner-password` e seu gerenciador de senhas |

## 1. Projeto no Google Cloud (uma vez)

```zsh
# gcloud CLI: https://cloud.google.com/sdk/docs/install
gcloud init                                   # login e escolha/criação do projeto
PROJECT=$(gcloud config get-value project)
PN=$(gcloud projects describe $PROJECT --format='value(projectNumber)')
REGION=southamerica-east1
# vincule uma conta de faturamento ao projeto no console (o uso fica no nível gratuito)
# e crie um alerta de orçamento de R$ 5 em Billing > Budgets
gcloud services enable run.googleapis.com secretmanager.googleapis.com \
  cloudbuild.googleapis.com artifactregistry.googleapis.com
```

## 2. Segredos (na sua máquina, sem copiar e colar o token)

```zsh
python login.py                               # pede usuário/senha do AVA e salva o token local
gcloud secrets create ava-token --data-file=$HOME/.config/furg-ava-mcp/token
openssl rand -hex 32 | tr -d '\n' | gcloud secrets create auth-secret --data-file=-
PW=$(openssl rand -base64 24); echo $PW      # guarde no seu gerenciador de senhas
printf %s "$PW" | gcloud secrets create owner-password --data-file=-; unset PW
for s in ava-token auth-secret owner-password; do
  gcloud secrets add-iam-policy-binding $s \
    --member="serviceAccount:$PN-compute@developer.gserviceaccount.com" \
    --role=roles/secretmanager.secretAccessor
done
gcloud projects add-iam-policy-binding $PROJECT \
  --member="serviceAccount:$PN-compute@developer.gserviceaccount.com" \
  --role=roles/run.builder
```

## 3. Deploy

```zsh
gcloud run deploy furg-ava-mcp --source . --region $REGION \
  --allow-unauthenticated --max-instances 1 --memory 512Mi \
  --set-env-vars PUBLIC_URL=https://furg-ava-mcp-$PN.$REGION.run.app \
  --set-secrets AVA_TOKEN=ava-token:latest,AUTH_SECRET=auth-secret:latest,OWNER_PASSWORD=owner-password:latest
URL=$(gcloud run services describe furg-ava-mcp --region $REGION --format='value(status.url)')
echo $URL      # se for diferente do PUBLIC_URL acima, rode:
# gcloud run services update furg-ava-mcp --region $REGION --update-env-vars PUBLIC_URL=$URL
curl -s $URL/health                           # ok
curl -si -X POST $URL/mcp | head -1           # 401 (esperado: pede OAuth)
```

`--allow-unauthenticated` só libera a porta de entrada; quem protege é o OAuth.
`--max-instances 1` mantém o bloqueio de códigos reusados
numa instância só.

## 4. Conectar no Claude

claude.ai > Settings > Connectors > Add custom connector:
- Nome: `AVA FURG`
- URL: `$URL/mcp`
- deixe Client ID e Client Secret em branco

Ao clicar em Connect abre a página "Liberar acesso ao seu AVA": digite a senha de dono.

## Manutenção

- **Token do AVA expirou** (`invalidtoken`): rode `python login.py` de novo e
  `gcloud secrets versions add ava-token --data-file=$HOME/.config/furg-ava-mcp/token`, depois
  `gcloud run services update furg-ava-mcp --region $REGION --update-secrets AVA_TOKEN=ava-token:latest`.
- **Desconectar tudo** (link vazou, celular perdido): adicione uma versão nova de `auth-secret`
  e rode o mesmo `update`; todos os tokens emitidos param de valer.
- **Logs**: `gcloud run services logs read furg-ava-mcp --region $REGION`. O token do AVA
  nunca aparece neles (o logger do httpx fica em WARNING).
