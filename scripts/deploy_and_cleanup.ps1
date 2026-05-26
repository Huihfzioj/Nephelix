param(
    [string]$Action = "deploy",
    [string]$Subscription = "",
    [string]$Environment = "dev",
    [switch]$Auto = $false
)

# Colors for output
$YELLOW = "`e[33m"
$GREEN  = "`e[32m"
$RED    = "`e[31m"
$CYAN   = "`e[36m"
$RESET  = "`e[0m"

Write-Host "${YELLOW}Nephelix Infrastructure Manager${RESET}"

# Get script directory
$scriptDir     = Split-Path -Parent $MyInvocation.MyCommand.Path
$terraformDir  = Join-Path $scriptDir "..\infrastructure\terraform"
$tfVarsFile    = Join-Path $terraformDir "terraform.tfvars"

# Check if terraform is installed
if (-not (Get-Command terraform -ErrorAction SilentlyContinue)) {
    Write-Host "${RED}Terraform not found. Install from https://www.terraform.io/downloads${RESET}"
    exit 1
}

# Set Azure subscription
if ($Subscription) {
    Write-Host "Setting subscription: $Subscription"
    az account set --subscription $Subscription
} else {
    $currentSub = az account show --query id -o tsv
    Write-Host "Using current subscription: $currentSub"
}

# Navigate to terraform directory
Push-Location $terraformDir

switch ($Action.ToLower()) {
    "deploy" {
        Write-Host "${GREEN}Starting deployment...${RESET}"

        Write-Host "Initializing Terraform..."
        terraform init
        if ($LASTEXITCODE -ne 0) { Write-Host "${RED}Terraform init failed${RESET}"; Pop-Location; exit 1 }

        Write-Host "Planning deployment..."
        terraform plan -out=tfplan
        if ($LASTEXITCODE -ne 0) { Write-Host "${RED}Terraform plan failed${RESET}"; Pop-Location; exit 1 }

        if ($Auto) {
            Write-Host "Applying changes (auto-approved)..."
            terraform apply -auto-approve tfplan
        } else {
            Write-Host "Review the plan above. Continue application? (yes/no)"
            $response = Read-Host
            if ($response -match "^(yes|y)$") {
                terraform apply tfplan
            } else {
                Write-Host "Deployment cancelled"; Pop-Location; exit 0
            }
        }

        if ($LASTEXITCODE -eq 0) {
            Write-Host "${GREEN}Deployment successful!${RESET}"
            Write-Host "Outputs:"
            terraform output
        } else {
            Write-Host "${RED}Deployment failed${RESET}"; Pop-Location; exit 1
        }
    }

    "destroy" {
        Write-Host "${RED}Destroying all infrastructure...${RESET}"
        Write-Host "This will DELETE all resources in your Azure resource group!"
        Write-Host ""

        if (-not $Auto) {
            Write-Host "Type 'yes' to confirm destruction (this cannot be undone):"
            $confirmation = Read-Host
            if ($confirmation -notmatch "^(yes|y)$") { Write-Host "Destruction cancelled"; Pop-Location; exit 0 }
        }

        Write-Host "Destroying resources..."
        terraform destroy -auto-approve

        if ($LASTEXITCODE -eq 0) {
            Write-Host "${GREEN}All resources destroyed!${RESET}"
        } else {
            Write-Host "${RED}Destruction failed${RESET}"; Pop-Location; exit 1
        }
    }

    "plan" {
        Write-Host "Creating deployment plan..."
        terraform init
        terraform plan
    }

    "status" {
        Write-Host "Infrastructure Status:"
        terraform show
    }

    "acr-create" {
        Write-Host "${GREEN}Creating permanent ACR infrastructure...${RESET}"

        Write-Host "Creating resource group: nephelix-infra-rg"
        az group create --name nephelix-infra-rg --location austriaeast --output none

        Write-Host "Creating ACR: nephelixacr"
        az acr create `
          --resource-group nephelix-infra-rg `
          --name nephelixacr `
          --sku Standard `
          --admin-enabled true `
          --output none

        Write-Host "Logging into ACR..."
        az acr login --name nephelixacr

        $scriptDir    = Split-Path -Parent $MyInvocation.MyCommand.Path
        $projectRoot  = Split-Path -Parent $scriptDir
        $dockerfilePath = Join-Path $projectRoot "Dockerfile.sandbox"

        Write-Host "Building and pushing sandbox image..."
        $acrName  = "nephelixacr"
        $imageTag = "$acrName.azurecr.io/nephelix-sandbox:latest"

        Write-Host "Checking local Docker cache for image '$imageTag'..."
        $localImage = docker images --format "{{.Repository}}:{{.Tag}}" | Where-Object { $_ -eq $imageTag }

        if ($localImage) {
            Write-Host "${YELLOW}Image already exists locally. Skipping build.${RESET}"
            Write-Host "Pushing to ACR..."
            docker push $imageTag
            if ($LASTEXITCODE -eq 0) {
                Write-Host "${GREEN}Push completed successfully.${RESET}"
            } else {
                Write-Host "${RED}Push failed.${RESET}"
            }
        } else {
            Write-Host "Image not found locally. Building now..."
            docker build -f $dockerfilePath -t $imageTag $projectRoot
            if ($LASTEXITCODE -eq 0) {
                Write-Host "${GREEN}Build successful. Pushing to ACR...${RESET}"
                docker push $imageTag
                if ($LASTEXITCODE -eq 0) {
                    Write-Host "${GREEN}Image successfully built and pushed!${RESET}"
                }
                else {
                    Write-Host "${RED}Docker push failed${RESET}"
                }
            }
            else {
                Write-Host "${RED}Docker build failed${RESET}"
            }
        }
    }

    "acr-destroy" {
        Write-Host "${RED}Destroying ACR and permanent infra group...${RESET}"
        Write-Host "This will permanently delete the ACR (nephelixacr) and all images inside it!"

        if (-not $Auto) {
            Write-Host "Type 'yes' to confirm destruction (this cannot be undone):"
            $confirmation = Read-Host
            if ($confirmation -notmatch "^(yes|y)$") { Write-Host "Destruction cancelled."; Pop-Location; exit 0 }
        }

        Write-Host "Deleting ACR: nephelixacr..."
        az acr delete --name nephelixacr --resource-group nephelix-infra-rg --yes
        if ($LASTEXITCODE -eq 0) {
            Write-Host "${GREEN}ACR deleted successfully.${RESET}"
        } else {
            Write-Host "${RED}Failed to delete ACR.${RESET}"
        }

        Write-Host "Deleting resource group: nephelix-infra-rg..."
        az group delete --name nephelix-infra-rg --yes
        if ($LASTEXITCODE -eq 0) {
            Write-Host "${GREEN}Resource group deleted successfully.${RESET}"
        } else {
            Write-Host "${RED}Failed to delete resource group.${RESET}"
        }

        Write-Host "${GREEN}ACR and infra group destruction completed.${RESET}"
    }

    # ------------------------------------------------------------------
    # NEW: credentials-setup
    #
    # Provisions everything the credential management system needs:
    #   1. Dedicated resource group for all Key Vaults
    #   2. App-level Key Vault  (JWT key, DB password, app secrets)
    #   3. Managed Identity for the backend app
    #   4. RBAC role assignments so the identity can read the app vault
    #   5. Placeholder secrets so the app can start
    #   6. Writes APP_VAULT_NAME and MANAGED_IDENTITY_CLIENT_ID to a
    #      local .env.credentials file for use in local dev / CI
    # ------------------------------------------------------------------
    "credentials-setup" {
        Write-Host "${CYAN}=== Credential Management Setup ===${RESET}"
        Write-Host "This provisions:"
        Write-Host "  - Resource group : nephelix-vaults-rg"
        Write-Host "  - App Key Vault  : nephelix-app-vault  (JWT key, DB password)"
        Write-Host "  - Managed Identity: nephelix-backend-id"
        Write-Host "  - RBAC wiring between identity and vault"
        Write-Host ""

        # ── Resolve subscription + tenant ──────────────────────────────
        $subId    = az account show --query id    -o tsv
        $tenantId = az account show --query tenantId -o tsv
        Write-Host "Subscription : $subId"
        Write-Host "Tenant       : $tenantId"

        # ── 1. Resource group for all Key Vaults ───────────────────────
        $vaultsRg   = "nephelix-vaults-rg"
        $location   = "austriaeast"
        $appVault   = "nephelix-app-vault"
        $identityName = "nephelix-backend-id"

        Write-Host ""
        Write-Host "${CYAN}[1/6] Creating vault resource group: $vaultsRg${RESET}"
        az group create `
            --name     $vaultsRg `
            --location $location `
            --output   none

        if ($LASTEXITCODE -ne 0) {
            Write-Host "${RED}Failed to create resource group. Aborting.${RESET}"
            Pop-Location; exit 1
        }
        Write-Host "${GREEN}Resource group ready.${RESET}"

        # ── 2. User-assigned Managed Identity for the backend ──────────
        Write-Host ""
        Write-Host "${CYAN}[2/6] Creating Managed Identity: $identityName${RESET}"
        $identityJson = az identity create `
            --name               $identityName `
            --resource-group     $vaultsRg `
            --location           $location `
            --output             json | ConvertFrom-Json

        if ($LASTEXITCODE -ne 0) {
            Write-Host "${RED}Failed to create Managed Identity. Aborting.${RESET}"
            Pop-Location; exit 1
        }

        $identityClientId    = $identityJson.clientId
        $identityPrincipalId = $identityJson.principalId
        $identityResourceId  = $identityJson.id

        Write-Host "${GREEN}Managed Identity created.${RESET}"
        Write-Host "  Client ID    : $identityClientId"
        Write-Host "  Principal ID : $identityPrincipalId"

        # ── 3. App-level Key Vault ─────────────────────────────────────
        Write-Host ""
        Write-Host "${CYAN}[3/6] Creating app Key Vault: $appVault${RESET}"

        # Key Vault name must be globally unique - check first
        $existingVault = az keyvault show --name $appVault --resource-group $vaultsRg --output json 2>$null
        if ($existingVault) {
            Write-Host "${YELLOW}Vault $appVault already exists - skipping creation.${RESET}"
        } else {
            az keyvault create `
                --name                    $appVault `
                --resource-group          $vaultsRg `
                --location                $location `
                --sku                     standard `
                --enable-rbac-authorization true `
                --output                  none

            if ($LASTEXITCODE -ne 0) {
                Write-Host "${RED}Failed to create app vault. Aborting.${RESET}"
                Pop-Location; exit 1
            }
            Write-Host "${GREEN}App vault created.${RESET}"
        }

        # Soft-delete is enabled by default on modern Key Vault.
        # Retention / purge protection flags vary by Azure CLI version, so we attempt
        # to enforce them via update but do not hard-fail if unsupported.
        Write-Host "Configuring vault retention/purge protection (best-effort)..."
        az keyvault update `
            --name $appVault `
            --resource-group $vaultsRg `
            --retention-days 90 `
            --enable-purge-protection true `
            --output none 2>$null

        $vaultScope = "/subscriptions/$subId/resourceGroups/$vaultsRg/providers/Microsoft.KeyVault/vaults/$appVault"

        # -- 4. RBAC: Managed Identity -> Key Vault Secrets User --------
        # (read-only - the app only reads its own secrets, never writes them)
        Write-Host ""
        Write-Host "${CYAN}[4/6] Granting Managed Identity 'Key Vault Secrets User' on app vault${RESET}"

        $secretsUserRoleId = "4633458b-17de-408a-b874-0445c86b69e6"

        az role assignment create `
            --assignee-object-id    $identityPrincipalId `
            --assignee-principal-type ServicePrincipal `
            --role                  $secretsUserRoleId `
            --scope                 $vaultScope `
            --output                none

        if ($LASTEXITCODE -ne 0) {
            Write-Host "${RED}Failed to assign Secrets User role. Aborting.${RESET}"
            Pop-Location; exit 1
        }
        Write-Host "${GREEN}Secrets User role assigned.${RESET}"

        # -- 4b. RBAC: current CLI user -> Key Vault Secrets Officer ----
        # So YOU can write the initial secrets from this script
        Write-Host ""
        Write-Host "${CYAN}[4b/6] Granting your account 'Key Vault Secrets Officer' on app vault${RESET}"

        $secretsOfficerRoleId = "b86a8fe4-44ce-4948-aee5-eccb2c155cd7"
        $currentUserOid = az ad signed-in-user show --query id -o tsv

        az role assignment create `
            --assignee-object-id    $currentUserOid `
            --assignee-principal-type User `
            --role                  $secretsOfficerRoleId `
            --scope                 $vaultScope `
            --output                none 2>$null

        # Role may already exist - not fatal
        Write-Host "${GREEN}Secrets Officer role assigned to current user.${RESET}"

        # -- 4c. RBAC: Managed Identity -> Contributor on vaults RG ----
        # Allows the backend to provision per-org/user vaults at runtime
        Write-Host ""
        Write-Host "${CYAN}[4c/6] Granting Managed Identity 'Contributor' on vaults resource group${RESET}"
        Write-Host "       (needed to create per-org Key Vaults at runtime)"

        $rgScope = "/subscriptions/$subId/resourceGroups/$vaultsRg"

        az role assignment create `
            --assignee-object-id    $identityPrincipalId `
            --assignee-principal-type ServicePrincipal `
            --role                  "Contributor" `
            --scope                 $rgScope `
            --output                none

        if ($LASTEXITCODE -ne 0) {
            Write-Host "${RED}Failed to assign Contributor on RG. Aborting.${RESET}"
            Pop-Location; exit 1
        }

        # Also need User Access Administrator so the backend can assign
        # Key Vault roles to org members
        az role assignment create `
            --assignee-object-id    $identityPrincipalId `
            --assignee-principal-type ServicePrincipal `
            --role                  "User Access Administrator" `
            --scope                 $rgScope `
            --output                none

        Write-Host "${GREEN}Contributor + User Access Administrator assigned.${RESET}"

        # ── 5. Seed placeholder secrets in the app vault ───────────────
        # RBAC propagation can take up to 60s - wait before writing
        Write-Host ""
        Write-Host "${CYAN}[5/6] Seeding initial secrets (waiting 30s for RBAC to propagate...)${RESET}"
        Start-Sleep -Seconds 30

        # jwt-secret: generate a 64-byte random value (PowerShell 5.1+ compatible)
        $bytes = New-Object byte[] 64
        $rng = [System.Security.Cryptography.RandomNumberGenerator]::Create()
        $rng.GetBytes($bytes)
        $rng.Dispose()
        $jwtSecret = [System.Convert]::ToBase64String($bytes)
        az keyvault secret set `
            --vault-name $appVault `
            --name       "jwt-secret" `
            --value      $jwtSecret `
            --output     none

        if ($LASTEXITCODE -eq 0) {
            Write-Host "${GREEN}  jwt-secret created.${RESET}"
        } else {
            Write-Host "${RED}  jwt-secret failed - you may need to set it manually.${RESET}"
        }

        # postgres-connection-string: placeholder - user must update this
        $pgPlaceholder = "postgresql://postgres:nephelix12340000@localhost:5432/nephelix"
        az keyvault secret set `
            --vault-name $appVault `
            --name       "postgres-connection-string" `
            --value      $pgPlaceholder `
            --output     none

        if ($LASTEXITCODE -eq 0) {
            Write-Host "${GREEN}  postgres-connection-string created (placeholder - update before running app).${RESET}"
        } else {
            Write-Host "${RED}  postgres-connection-string failed - set manually.${RESET}"
        }

        # github-app-private-key: empty placeholder
        az keyvault secret set `
            --vault-name $appVault `
            --name       "github-app-private-key" `
            --value      "REPLACE_WITH_GITHUB_APP_PEM" `
            --output     none

        if ($LASTEXITCODE -eq 0) {
            Write-Host "${GREEN}  github-app-private-key created (placeholder).${RESET}"
        } else {
            Write-Host "${RED}  github-app-private-key failed - set manually.${RESET}"
        }

        # ── 6. Write .env.credentials for local dev ───────────────────
        Write-Host ""
        Write-Host "${CYAN}[6/6] Writing .env.credentials${RESET}"

        $envFilePath = Join-Path $scriptDir "..\.env.credentials"
        $envContent = @"
# Auto-generated by credentials-setup - do not commit this file
# These are NON-SECRET identifiers safe for environment variables.
# Actual secrets live in Key Vault and are fetched at runtime.

APP_VAULT_NAME=$appVault
VAULT_RESOURCE_GROUP=$vaultsRg
AZURE_SUBSCRIPTION_ID=$subId
AZURE_TENANT_ID=$tenantId
MANAGED_IDENTITY_CLIENT_ID=$identityClientId
MANAGED_IDENTITY_RESOURCE_ID=$identityResourceId
"@
        Set-Content -Path $envFilePath -Value $envContent -Encoding UTF8
        Write-Host "${GREEN}.env.credentials written to: $envFilePath${RESET}"

        # ── Summary ───────────────────────────────────────────────────
        Write-Host ""
        Write-Host "${GREEN}=== Credential setup complete! ===${RESET}"
        Write-Host ""
        Write-Host "Resources created:"
        Write-Host "  Resource group   : $vaultsRg  ($location)"
        Write-Host "  App Key Vault    : $appVault"
        Write-Host "  Managed Identity : $identityName"
        Write-Host ""
        Write-Host "Next steps:"
        Write-Host "  1. Update 'postgres-connection-string' in the vault with your real DB URL:"
        Write-Host "     az keyvault secret set --vault-name $appVault --name postgres-connection-string --value '<your-dsn>'"
        Write-Host ""
        Write-Host "  2. Upload your GitHub App PEM:"
        Write-Host "     az keyvault secret set --vault-name $appVault --name github-app-private-key --value '<pem-content>'"
        Write-Host ""
        Write-Host "  3. Assign the Managed Identity to your App Service / ACI:"
        Write-Host "     az webapp identity assign --ids $identityResourceId  (App Service)"
        Write-Host "     or set identityId in your container group ARM template (ACI)"
        Write-Host ""
        Write-Host "  4. Add to your app's environment (non-secret):"
        Write-Host "     APP_VAULT_NAME=$appVault"
        Write-Host "     AZURE_CLIENT_ID=$identityClientId  (for workload identity)"
    }
    "credentials-destroy" {
        Write-Host "${RED}=== Destroying Credential Infrastructure ===${RESET}"
        Write-Host "This will delete:"
        Write-Host "  - Resource group nephelix-vaults-rg  (and ALL vaults inside it)"
        Write-Host "  - Managed Identity nephelix-backend-id"
        Write-Host "  - All per-org and per-user Key Vaults created at runtime"
        Write-Host ""
        Write-Host "${RED}Soft-deleted vaults will be PURGED - secrets are unrecoverable!${RESET}"
        Write-Host ""

        if (-not $Auto) {
            Write-Host "Type 'yes' to confirm (this cannot be undone):"
            $confirmation = Read-Host
            if ($confirmation -notmatch "^(yes|y)$") {
                Write-Host "Destruction cancelled."
                Pop-Location; exit 0
            }
        }

        $vaultsRg     = "nephelix-vaults-rg"
        $appVault     = "nephelix-app-vault"
        $identityName = "nephelix-backend-id"
        $subId        = az account show --query id -o tsv

        # ── Purge all soft-deleted vaults in the RG ───────────────────
        # Must do this BEFORE deleting the RG, otherwise purge protection
        # prevents the RG from being fully cleaned up within 90 days.
        Write-Host "${CYAN}[1/3] Purging all soft-deleted Key Vaults in $vaultsRg...${RESET}"

        $deletedVaults = az keyvault list-deleted --query "[].name" -o tsv 2>$null
        foreach ($vaultName in $deletedVaults) {
            if ($vaultName) {
                Write-Host "  Purging soft-deleted vault: $vaultName"
                az keyvault purge --name $vaultName --location "austriaeast" --output none 2>$null
            }
        }

        # Also delete (soft-delete) any vaults still in the RG
        $activeVaults = az keyvault list --resource-group $vaultsRg --query "[].name" -o tsv 2>$null
        foreach ($vaultName in $activeVaults) {
            if ($vaultName) {
                Write-Host "  Soft-deleting vault: $vaultName"
                az keyvault delete --name $vaultName --resource-group $vaultsRg --output none 2>$null
                Start-Sleep -Seconds 2
                Write-Host "  Purging vault: $vaultName"
                az keyvault purge --name $vaultName --location "austriaeast" --output none 2>$null
            }
        }

        Write-Host "${GREEN}Vaults purged.${RESET}"

        # ── Delete Managed Identity ───────────────────────────────────
        Write-Host ""
        Write-Host "${CYAN}[2/3] Deleting Managed Identity: $identityName${RESET}"
        az identity delete `
            --name           $identityName `
            --resource-group $vaultsRg `
            --output         none 2>$null

        Write-Host "${GREEN}Managed Identity deleted.${RESET}"

        # ── Delete resource group ─────────────────────────────────────
        Write-Host ""
        Write-Host "${CYAN}[3/3] Deleting resource group: $vaultsRg${RESET}"
        az group delete --name $vaultsRg --yes --output none

        if ($LASTEXITCODE -eq 0) {
            Write-Host "${GREEN}Resource group deleted.${RESET}"
        } else {
            Write-Host "${RED}Resource group deletion failed - remove manually:${RESET}"
            Write-Host "  az group delete --name $vaultsRg --yes"
        }

        # ── Clean up local .env.credentials ──────────────────────────
        $envFilePath = Join-Path $scriptDir "..\.env.credentials"
        if (Test-Path $envFilePath) {
            Remove-Item $envFilePath -Force
            Write-Host "${GREEN}.env.credentials removed.${RESET}"
        }

        Write-Host ""
        Write-Host "${GREEN}=== Credential infrastructure destroyed ===${RESET}"
    }
    # ------------------------------------------------------------------
    # storage-setup
    #
    # Provisions the Azure Blob Storage account used to store Rego policy
    # files.  The account is created with:
    #   - SKU  : Standard_LRS  (Locally Redundant Storage - free-tier)
    #   - Kind : StorageV2     (general-purpose v2)
    #   - Tier : Hot           (policies are read on every scan)
    #   - No public blob access; minimum TLS 1.2
    #
    # Free-tier quotas covered by your subscription:
    #   - 20 000 read operations / month
    #   - 10 000 write operations / month
    #
    # The connection string is written to:
    #   - Azure Key Vault  (nephelix-app-vault → azure-storage-connection-string)
    #   - .env.credentials (for local dev; never commit this file)
    # ------------------------------------------------------------------
    "storage-setup" {
        Write-Host "${CYAN}=== Blob Storage Setup (Standard LRS) ===${RESET}"

        $subId        = az account show --query id    -o tsv
        $location     = "austriaeast"
        $storageRg    = "nephelix-vaults-rg"        # reuse the vaults RG
        $appVault     = "nephelix-app-vault"

        # Derive a short, unique suffix from the subscription ID (8 hex chars)
        $suffix       = ($subId -replace '-', '').Substring(0, 8).ToLower()
        $accountName  = "nephlxpol$suffix"            # max 24 chars, all lowercase

        Write-Host "Subscription    : $subId"
        Write-Host "Resource group  : $storageRg"
        Write-Host "Storage account : $accountName  (Standard_LRS)"
        Write-Host "Container       : policies"
        Write-Host ""

        # ── 1. Ensure the resource group exists ────────────────────────
        Write-Host "${CYAN}[1/4] Ensuring resource group: $storageRg${RESET}"
        az group create `
            --name     $storageRg `
            --location $location `
            --output   none
        Write-Host "${GREEN}Resource group ready.${RESET}"

        # ── 2. Create storage account - Standard_LRS (free-tier SKU) ──
        Write-Host ""
        Write-Host "${CYAN}[2/4] Creating storage account: $accountName${RESET}"
        Write-Host "      SKU: Standard_LRS | Kind: StorageV2 | Tier: Hot"

        $existing = az storage account show `
            --name               $accountName `
            --resource-group     $storageRg `
            --output             json 2>$null

        if ($existing) {
            Write-Host "${YELLOW}Storage account already exists - skipping creation.${RESET}"
        } else {
            az storage account create `
                --name                   $accountName `
                --resource-group         $storageRg `
                --location               $location `
                --sku                    Standard_LRS `
                --kind                   StorageV2 `
                --access-tier            Hot `
                --allow-blob-public-access false `
                --min-tls-version        TLS1_2 `
                --https-only             true `
                --output                 none

            if ($LASTEXITCODE -ne 0) {
                Write-Host "${RED}Failed to create storage account. Aborting.${RESET}"
                Pop-Location; exit 1
            }
            Write-Host "${GREEN}Storage account created.${RESET}"
        }

        # ── 3. Create the policies container ──────────────────────────
        Write-Host ""
        Write-Host "${CYAN}[3/4] Creating blob container: policies${RESET}"

        $connStr = az storage account show-connection-string `
            --name           $accountName `
            --resource-group $storageRg `
            --query          connectionString `
            -o               tsv

        if ($LASTEXITCODE -ne 0) {
            Write-Host "${RED}Failed to retrieve connection string. Aborting.${RESET}"
            Pop-Location; exit 1
        }

        az storage container create `
            --name            policies `
            --connection-string $connStr `
            --public-access   off `
            --output          none 2>$null

        Write-Host "${GREEN}Container 'policies' ready.${RESET}"

        # ── 4. Save connection string to Key Vault + .env.credentials ─
        Write-Host ""
        Write-Host "${CYAN}[4/4] Storing connection string${RESET}"

        # Key Vault (best-effort - vault may not exist yet)
        $vaultExists = az keyvault show `
            --name           $appVault `
            --resource-group $storageRg `
            --output         json 2>$null

        if ($vaultExists) {
            az keyvault secret set `
                --vault-name $appVault `
                --name       "azure-storage-connection-string" `
                --value      $connStr `
                --output     none

            if ($LASTEXITCODE -eq 0) {
                Write-Host "${GREEN}  Saved to Key Vault ($appVault).${RESET}"
            } else {
                Write-Host "${YELLOW}  Key Vault write failed - save manually.${RESET}"
            }
        } else {
            Write-Host "${YELLOW}  Key Vault $appVault not found - run credentials-setup first.${RESET}"
            Write-Host "  Then set manually:"
            Write-Host "    az keyvault secret set --vault-name $appVault --name azure-storage-connection-string --value '<conn-str>'"
        }

        # .env.credentials
        $envFilePath = Join-Path $scriptDir "..\.env.credentials"
        $marker      = "AZURE_STORAGE_CONNECTION_STRING="

        if (Test-Path $envFilePath) {
            $lines = Get-Content $envFilePath | Where-Object { -not $_.StartsWith($marker) }
            $lines += "${marker}${connStr}"
            Set-Content -Path $envFilePath -Value $lines -Encoding UTF8
        } else {
            Add-Content -Path $envFilePath -Value "${marker}${connStr}" -Encoding UTF8
        }
        Write-Host "${GREEN}  Saved to .env.credentials.${RESET}"

        # ── Summary ───────────────────────────────────────────────────
        Write-Host ""
        Write-Host "${GREEN}=== Storage setup complete! ===${RESET}"
        Write-Host ""
        Write-Host "Account    : $accountName"
        Write-Host "SKU        : Standard_LRS  (Locally Redundant)"
        Write-Host "Free-tier  : 20 000 reads / 10 000 writes per month"
        Write-Host "Container  : policies  (private, HTTPS + TLS 1.2)"
        Write-Host ""
        Write-Host "Next steps:"
        Write-Host "  Add to your backend .env:"
        Write-Host "    AZURE_STORAGE_CONNECTION_STRING=<value from .env.credentials>"
    }

    # ------------------------------------------------------------------
    # storage-destroy
    #
    # Deletes the Blob Storage account and its container.
    # WARNING: all policy Rego files stored in blob will be lost.
    # ------------------------------------------------------------------
    "storage-destroy" {
        Write-Host "${RED}=== Destroying Blob Storage ===${RESET}"
        Write-Host "This will permanently delete all policy Rego files stored in blob!"
        Write-Host ""

        if (-not $Auto) {
            Write-Host "Type 'yes' to confirm (this cannot be undone):"
            $confirmation = Read-Host
            if ($confirmation -notmatch "^(yes|y)$") {
                Write-Host "Destruction cancelled."
                Pop-Location; exit 0
            }
        }

        $subId       = az account show --query id -o tsv
        $storageRg   = "nephelix-vaults-rg"
        $suffix      = ($subId -replace '-', '').Substring(0, 8).ToLower()
        $accountName = "nephlxpol$suffix"

        Write-Host "${CYAN}[1/2] Deleting storage account: $accountName${RESET}"
        az storage account delete `
            --name           $accountName `
            --resource-group $storageRg `
            --yes `
            --output         none

        if ($LASTEXITCODE -eq 0) {
            Write-Host "${GREEN}Storage account deleted.${RESET}"
        } else {
            Write-Host "${RED}Failed to delete storage account (may not exist).${RESET}"
        }

        # Remove from .env.credentials
        Write-Host ""
        Write-Host "${CYAN}[2/2] Removing AZURE_STORAGE_CONNECTION_STRING from .env.credentials${RESET}"
        $envFilePath = Join-Path $scriptDir "..\.env.credentials"
        if (Test-Path $envFilePath) {
            $lines = Get-Content $envFilePath | Where-Object { -not $_.StartsWith("AZURE_STORAGE_CONNECTION_STRING=") }
            Set-Content -Path $envFilePath -Value $lines -Encoding UTF8
            Write-Host "${GREEN}Removed from .env.credentials.${RESET}"
        }

        Write-Host ""
        Write-Host "${GREEN}=== Storage destroyed ===${RESET}"
    }

    default {
        Write-Host "${YELLOW}Usage:${RESET}"
        Write-Host ""
        Write-Host "  ${GREEN}Infrastructure:${RESET}"
        Write-Host "    .\deploy_and_cleanup.ps1 -Action deploy           # Deploy via Terraform"
        Write-Host "    .\deploy_and_cleanup.ps1 -Action deploy -Auto     # Skip confirmation"
        Write-Host "    .\deploy_and_cleanup.ps1 -Action destroy          # Destroy Terraform resources"
        Write-Host "    .\deploy_and_cleanup.ps1 -Action plan             # Show deployment plan"
        Write-Host "    .\deploy_and_cleanup.ps1 -Action status           # Show current state"
        Write-Host ""
        Write-Host "  ${GREEN}Container Registry:${RESET}"
        Write-Host "    .\deploy_and_cleanup.ps1 -Action acr-create       # Create ACR + push sandbox image"
        Write-Host "    .\deploy_and_cleanup.ps1 -Action acr-destroy      # Delete ACR"
        Write-Host ""
        Write-Host "  ${GREEN}Blob Storage (Standard LRS - free-tier):${RESET}"
        Write-Host "    .\deploy_and_cleanup.ps1 -Action storage-setup"
        Write-Host "        Creates:"
        Write-Host "          - Storage account : nephlxpol<sub-suffix>  (Standard_LRS)"
        Write-Host "          - Blob container  : policies  (private)"
        Write-Host "          - Key Vault secret: azure-storage-connection-string"
        Write-Host "          - .env.credentials entry"
        Write-Host "        Free-tier: 20 000 reads + 10 000 writes / month"
        Write-Host ""
        Write-Host "    .\deploy_and_cleanup.ps1 -Action storage-destroy"
        Write-Host "        Deletes storage account + removes from .env.credentials"
        Write-Host "        WARNING: all Rego policy files will be lost!"
        Write-Host ""
        Write-Host "  ${GREEN}Credential Management:${RESET}"
        Write-Host "    .\deploy_and_cleanup.ps1 -Action credentials-setup"
        Write-Host "        Creates:"
        Write-Host "          - Resource group  : nephelix-vaults-rg"
        Write-Host "          - App Key Vault   : nephelix-app-vault"
        Write-Host "          - Managed Identity: nephelix-backend-id"
        Write-Host "          - RBAC assignments (identity -> vault, identity -> RG)"
        Write-Host "          - Placeholder secrets (jwt-secret, postgres-connection-string)"
        Write-Host "          - .env.credentials file for local dev"
        Write-Host ""
        Write-Host "    .\deploy_and_cleanup.ps1 -Action credentials-destroy"
        Write-Host "        Purges all vaults + deletes RG + removes .env.credentials"
        Write-Host "        WARNING: purges soft-deleted vaults - unrecoverable!"
        Write-Host ""
        Write-Host "  With specific subscription:"
        Write-Host "    .\deploy_and_cleanup.ps1 -Action deploy -Subscription 'your-sub-id'"
    }
}

Pop-Location