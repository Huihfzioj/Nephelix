param(
    [string]$BaseUrl = "http://127.0.0.1:8000",
    [string]$PgContainer = "nephelix-db",
    [string]$PgUser = "postgres",
    [string]$PgDb = "nephelix",
    [string]$DatabaseUrl = "",
    [string]$UserEmail = "alice@example.com",
    [string]$PythonPath = ".\\env\\Scripts\\python.exe",
    [string]$OrgSlugPrefix = "e2e-org",
    [string]$CredentialName = "prod-github-token"
)

$ErrorActionPreference = "Stop"

function Require-Env($name) {
    $val = [Environment]::GetEnvironmentVariable($name)
    if ([string]::IsNullOrWhiteSpace($val)) {
        throw "Missing required environment variable: $name"
    }
}

function Ensure-ApiBaseUrl {
    if ($BaseUrl -match "^(postgres|mysql|mariadb|mssql|sqlite)://") {
        throw "BaseUrl looks like a DATABASE url. Use -BaseUrl http://127.0.0.1:8000 and pass your DB url via -DatabaseUrl."
    }
}

function CurlJson($method, $url, $token, $bodyObj = $null) {
    # Write body to a temp file to avoid all Windows shell quoting issues.
    # curl.exe -d @file reads the file directly — no quote mangling possible.
    $tmpFile = $null
    if ($null -ne $bodyObj) {
        $tmpFile = [System.IO.Path]::GetTempFileName()
        # Depth 10 handles nested objects; -Compress removes whitespace
        $bodyObj | ConvertTo-Json -Compress -Depth 10 | Set-Content -Encoding UTF8 -Path $tmpFile
    }

    try {
        $curlArgs = @(
            "-sS",
            "--fail-with-body",
            "-X", $method,
            $url,
            "-H", "Authorization: Bearer $token",
            "-H", "Content-Type: application/json"
        )
        if ($null -ne $tmpFile) {
            $curlArgs += @("-d", "@$tmpFile")
        }

        $out = & curl.exe @curlArgs 2>&1
        $code = $LASTEXITCODE
        if ($code -ne 0) {
            Write-Host ""
            Write-Host "HTTP call failed:"
            Write-Host "  Method : $method"
            Write-Host "  URL    : $url"
            if ($null -ne $tmpFile) {
                Write-Host "  Body   : $(Get-Content $tmpFile -Raw)"
            }
            Write-Host "  Response: $out"
            throw "curl failed calling $method $url (exit $code)"
        }
        return $out
    } finally {
        if ($null -ne $tmpFile -and (Test-Path $tmpFile)) {
            Remove-Item $tmpFile -Force
        }
    }
}

# --- Required env for real Azure + vault wiring ---
Require-Env "APP_VAULT_NAME"
Require-Env "AZURE_SUBSCRIPTION_ID"
Require-Env "AZURE_TENANT_ID"
Ensure-ApiBaseUrl

Write-Host "== E2E Credential Management Test =="
Write-Host "BaseUrl        : $BaseUrl"
Write-Host "Postgres        : container=$PgContainer db=$PgDb user=$PgUser"
Write-Host "App vault       : $env:APP_VAULT_NAME"

# --- 0) Ensure DB schema exists ---
Write-Host ""
Write-Host "[0/6] Ensuring DB schema exists (direct Postgres DDL)"
$ddl = @"
CREATE TABLE IF NOT EXISTS users (
  id uuid PRIMARY KEY,
  email varchar(255) UNIQUE NOT NULL,
  display_name varchar(255),
  entra_oid varchar(255) UNIQUE,
  password_hash varchar(255),
  is_active boolean NOT NULL DEFAULT true,
  created_at timestamptz DEFAULT now(),
  personal_vault_name varchar(128)
);

CREATE TABLE IF NOT EXISTS organizations (
  id uuid PRIMARY KEY,
  name varchar(255) UNIQUE NOT NULL,
  slug varchar(128) UNIQUE NOT NULL,
  vault_name varchar(128),
  created_at timestamptz DEFAULT now()
);

CREATE TABLE IF NOT EXISTS org_memberships (
  id uuid PRIMARY KEY,
  user_id uuid NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  org_id uuid NOT NULL REFERENCES organizations(id) ON DELETE CASCADE,
  role varchar(32) NOT NULL DEFAULT 'member',
  invited_by uuid NULL,
  joined_at timestamptz DEFAULT now(),
  UNIQUE(user_id, org_id)
);
"@

$ddl | docker exec -i $PgContainer psql -U $PgUser -d $PgDb -v ON_ERROR_STOP=1 | Out-Host

# --- 1) Seed a user directly in Postgres (upsert) ---
$userId = [guid]::NewGuid().ToString()
$createdAt = (Get-Date).ToUniversalTime().ToString("yyyy-MM-ddTHH:mm:ssZ")
$sql = @"
INSERT INTO users (id, email, display_name, entra_oid, password_hash, is_active, created_at, personal_vault_name)
VALUES ('$userId', '$UserEmail', 'E2E User', NULL, NULL, TRUE, '$createdAt', NULL)
ON CONFLICT (email) DO UPDATE SET id = users.id
RETURNING id;
"@

Write-Host ""
Write-Host "[1/6] Seeding user in Postgres: $UserEmail"

# Run psql and collect output as a proper array of lines
$rawLines = docker exec $PgContainer psql -U $PgUser -d $PgDb -t -A -c $sql
Write-Host "DEBUG psql raw output:"
$rawLines | ForEach-Object { Write-Host "  LINE: [$_]" }

$uuidPattern = "[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
$userId = $null
foreach ($line in $rawLines) {
    $cleaned = ([string]$line).Trim().TrimEnd("`r")
    if ($cleaned -match "^$uuidPattern$") { $userId = $cleaned; break }
    if ($cleaned -match $uuidPattern)     { $userId = $Matches[0]; break }
}

# ON CONFLICT DO UPDATE may not trigger RETURNING — fall back to SELECT
if ([string]::IsNullOrWhiteSpace($userId)) {
    Write-Host "UUID not in INSERT output, querying by email..."
    $sel = docker exec $PgContainer psql -U $PgUser -d $PgDb -t -A -c "SELECT id FROM users WHERE email='$UserEmail' LIMIT 1;"
    foreach ($line in $sel) {
        $cleaned = ([string]$line).Trim().TrimEnd("`r")
        if ($cleaned -match "^$uuidPattern$") { $userId = $cleaned; break }
    }
}

if ([string]::IsNullOrWhiteSpace($userId)) {
    throw "Could not extract UUID from psql output. Check DEBUG lines above."
}
Write-Host "UserId: $userId"

# --- 2) Read jwt-secret from Key Vault ---
Write-Host ""
Write-Host "[2/6] Reading jwt-secret from Key Vault: $env:APP_VAULT_NAME"
$jwtSecret = az keyvault secret show --vault-name $env:APP_VAULT_NAME --name jwt-secret --query value -o tsv
if (-not $jwtSecret) {
    Write-Host ""
    Write-Host "Key Vault read failed. Fix RBAC with one of these:"
    Write-Host "  az role assignment create --assignee-object-id <your-object-id> --assignee-principal-type User --role `"Key Vault Secrets Officer`" --scope /subscriptions/$env:AZURE_SUBSCRIPTION_ID/resourceGroups/nephelix-vaults-rg/providers/Microsoft.KeyVault/vaults/$env:APP_VAULT_NAME"
    Write-Host ""
    throw "Failed to read jwt-secret from Key Vault."
}

# --- 3) Mint a JWT directly with PyJWT (no app import needed) ---
Write-Host ""
Write-Host "[3/6] Minting JWT for user_id=$userId"

# Write the mint script to a temp file so the here-string doesn't
# have to escape $userId / $UserEmail / $jwtSecret inside PowerShell
$mintScript = [System.IO.Path]::GetTempFileName() -replace "\.tmp$", ".py"
@"
import jwt, time, sys
secret = sys.argv[1]
user_id = sys.argv[2]
email = sys.argv[3]
payload = {
    'sub':     user_id,
    'email':   email,
    'org_ids': [],
    'iat':     int(time.time()),
    'exp':     int(time.time()) + 28800,
}
print(jwt.encode(payload, secret, algorithm='HS256'))
"@ | Set-Content -Encoding UTF8 -Path $mintScript

$token = & $PythonPath $mintScript $jwtSecret $userId $UserEmail 2>&1
Remove-Item $mintScript -Force

if (-not $token -or $token -match "Error|Traceback") {
    Write-Host "Token mint failed: $token"
    throw "Failed to mint JWT token."
}
Write-Host "Token minted OK (length=$($token.Length))"

# Debug call — use a unique suffix so reruns don't hit the unique-name constraint
$dbgSuffix = [guid]::NewGuid().ToString('N').Substring(0, 6)
$dbgSlug   = "e2e-dbg-$dbgSuffix"
$dbgName   = "E2E Org Debug $dbgSuffix"
$dbgTmp = [System.IO.Path]::GetTempFileName()
"{`"name`":`"$dbgName`",`"slug`":`"$dbgSlug`"}" | Set-Content -Encoding UTF8 -Path $dbgTmp
$debugOut = & curl.exe -sS -X POST "$BaseUrl/organizations/" `
    -H "Authorization: Bearer $token" `
    -H "Content-Type: application/json" `
    -d "@$dbgTmp" 2>&1
Remove-Item $dbgTmp -Force
Write-Host "DEBUG org create response: $debugOut"

# --- 4) Create org (provisions a real org Key Vault) ---
$slug = "$OrgSlugPrefix-$([guid]::NewGuid().ToString('N').Substring(0,8))"
$orgName = "E2E Org $([guid]::NewGuid().ToString('N').Substring(0,6))"
Write-Host ""
Write-Host "[4/6] Creating org: slug=$slug"
$orgJson = CurlJson "POST" "$BaseUrl/organizations/" $token @{ name = $orgName; slug = $slug }
$org = $orgJson | ConvertFrom-Json
$orgId = $org.id
$orgVault = $org.vault_name

Write-Host "OrgId      : $orgId"
Write-Host "Org vault  : $orgVault"
if (-not $orgId)    { throw "Org create did not return id." }
if (-not $orgVault) { throw "Org create did not return vault_name." }

# --- 5) Create / list / rotate / delete credential ---
Write-Host ""
Write-Host "[5/6] Creating org credential: $CredentialName"
CurlJson "POST" "$BaseUrl/credentials/orgs/$orgId" $token @{
    name            = $CredentialName
    value           = "secret123"
    credential_type = "github_token"
} | Out-Host

Write-Host "Listing org credentials (metadata only)"
CurlJson "GET" "$BaseUrl/credentials/orgs/$orgId" $token | Out-Host

Write-Host "Rotating credential"
CurlJson "POST" "$BaseUrl/credentials/orgs/$orgId/$CredentialName/rotate" $token @{
    new_value = "rotated456"
} | Out-Host

# --- 6) Verify in Azure Key Vault ---
Write-Host ""
Write-Host "[6/6] Verifying secret exists in org vault (Azure): vault=$orgVault name=$CredentialName"
az keyvault secret show --vault-name $orgVault --name $CredentialName --query "{name:name,id:id}" -o json | Out-Host

Write-Host ""
Write-Host "Deleting credential"
& curl.exe -sS -X DELETE "$BaseUrl/credentials/orgs/$orgId/$CredentialName" `
    -H "Authorization: Bearer $token" | Out-Host

Write-Host ""
Write-Host "E2E test completed successfully."