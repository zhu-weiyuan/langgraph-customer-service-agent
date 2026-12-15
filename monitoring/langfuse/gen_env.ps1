# 生成本地 monitoring/langfuse/.env（随机密钥，不回显）。仅本机使用，不入库。
$ErrorActionPreference = "Stop"
$dir = Split-Path -Parent $MyInvocation.MyCommand.Path
$envPath = Join-Path $dir ".env"

function Hex([int]$bytes) {
  $b = New-Object byte[] $bytes
  [System.Security.Cryptography.RandomNumberGenerator]::Create().GetBytes($b)
  return ([BitConverter]::ToString($b) -replace '-', '').ToLower()
}

$pgPass   = Hex 16
$salt     = Hex 32
$encKey   = Hex 32
$nextSec  = Hex 32
$chPass   = Hex 16
$redisAuth= Hex 32
$minioPw  = Hex 32
$pk       = "pk-lf-" + (Hex 12)
$sk       = "sk-lf-" + (Hex 16)
$adminPw  = Hex 12

$lines = @(
  "LANGFUSE_IMAGE_TAG=4",
  "NEXTAUTH_URL=http://localhost:3001",
  "POSTGRES_USER=postgres",
  "POSTGRES_PASSWORD=$pgPass",
  "POSTGRES_DB=postgres",
  "DATABASE_URL=postgresql://postgres:$pgPass@postgres:5432/postgres",
  "SALT=$salt",
  "ENCRYPTION_KEY=$encKey",
  "NEXTAUTH_SECRET=$nextSec",
  "CLICKHOUSE_USER=clickhouse",
  "CLICKHOUSE_PASSWORD=$chPass",
  "REDIS_AUTH=$redisAuth",
  "MINIO_ROOT_USER=minio",
  "MINIO_ROOT_PASSWORD=$minioPw",
  "LANGFUSE_INIT_ORG_ID=local-cs-org",
  "LANGFUSE_INIT_ORG_NAME=Local CS Org",
  "LANGFUSE_INIT_PROJECT_ID=local-cs-project",
  "LANGFUSE_INIT_PROJECT_NAME=langgraph-customer-service-agent",
  "LANGFUSE_INIT_PROJECT_PUBLIC_KEY=$pk",
  "LANGFUSE_INIT_PROJECT_SECRET_KEY=$sk",
  "LANGFUSE_INIT_USER_EMAIL=admin@langfuse.local",
  "LANGFUSE_INIT_USER_NAME=Langfuse Admin",
  "LANGFUSE_INIT_USER_PASSWORD=$adminPw",
  "TELEMETRY_ENABLED=false"
)
Set-Content -Path $envPath -Value $lines -Encoding ASCII

# 保存 Basic 鉴权头供 CS .env 使用（本地文件，不入库不回显）
$pair = "$pk`:$sk"
$bytes = [System.Text.Encoding]::ASCII.GetBytes($pair)
$basic = [Convert]::ToBase64String($bytes)
Set-Content -Path (Join-Path $dir ".basic_auth") -Value $basic -Encoding ASCII

"env written: $envPath ; pk_len=$($pk.Length) sk_len=$($sk.Length) admin_pw_len=$($adminPw.Length)"
