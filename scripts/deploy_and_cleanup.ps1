param(
    [string]$Action = "deploy",
    [string]$Subscription = "",
    [string]$Environment = "dev",
    [switch]$Auto = $false
)

# Colors for output
$YELLOW = "`e[33m"
$GREEN = "`e[32m"
$RED = "`e[31m"
$RESET = "`e[0m"

Write-Host "${YELLOW}Nephelix Infrastructure Manager${RESET}"

# Get script directory
$scriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$terraformDir = Join-Path $scriptDir "..\infrastructure\terraform"
$tfVarsFile = Join-Path $terraformDir "terraform.tfvars"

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
        
        # Initialize Terraform
        Write-Host "Initializing Terraform..."
        terraform init
        
        if ($LASTEXITCODE -ne 0) {
            Write-Host "${RED}Terraform init failed${RESET}"
            Pop-Location
            exit 1
        }
        
        # Plan
        Write-Host "Planning deployment..."
        terraform plan -out=tfplan
        
        if ($LASTEXITCODE -ne 0) {
            Write-Host "${RED}Terraform plan failed${RESET}"
            Pop-Location
            exit 1
        }
        
        # Apply
        if ($Auto) {
            Write-Host "Applying changes (auto-approved)..."
            terraform apply -auto-approve tfplan
        } else {
            Write-Host "Review the plan above. Continue application? (yes/no)"
            $response = Read-Host
            if ($response -match "^(yes|y)$") {
                terraform apply tfplan
            } else {
                Write-Host "Deployment cancelled"
                Pop-Location
                exit 0
            }
        }
        
        if ($LASTEXITCODE -eq 0) {
            Write-Host "${GREEN}Deployment successful!${RESET}"
            Write-Host "Outputs:"
            terraform output
        } else {
            Write-Host "${RED}Deployment failed${RESET}"
            Pop-Location
            exit 1
        }
    }
    
    "destroy" {
        Write-Host "${RED}Destroying all infrastructure...${RESET}"
        Write-Host "This will DELETE all resources in your Azure resource group!"
        Write-Host ""
        
        if (-not $Auto) {
            Write-Host "Type 'yes' to confirm destruction (this cannot be undone):"
            $confirmation = Read-Host
            
            if ($confirmation -notmatch "^(yes|y)$") {
                Write-Host "Destruction cancelled"
                Pop-Location
                exit 0
            }
        }
        
        Write-Host "Destroying resources..."
        terraform destroy -auto-approve
        
        if ($LASTEXITCODE -eq 0) {
            Write-Host "${GREEN}All resources destroyed!${RESET}"
        } else {
            Write-Host "${RED}Destruction failed${RESET}"
            Pop-Location
            exit 1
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

        # Create permanent resource group
        Write-Host "Creating resource group: nephelix-infra-rg"
        az group create --name nephelix-infra-rg --location austriaeast --output none

        # Create ACR
        Write-Host "Creating ACR: nephelixacr"
        az acr create `
          --resource-group nephelix-infra-rg `
          --name nephelixacr `
          --sku Standard `
          --admin-enabled true `
          --output none

        # Login to ACR
        Write-Host "Logging into ACR..."
        az acr login --name nephelixacr

        # === IMPORTANT: Build from project ROOT, not terraform folder ===
        $scriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
        $projectRoot = Split-Path -Parent $scriptDir
        $dockerfilePath = Join-Path $projectRoot "Dockerfile.sandbox"

        Write-Host "Building and pushing sandbox image..."
        $acrName = "nephelixacr"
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
        }
        else {
            # Image does NOT exist locally → build it
            Write-Host "Image not found locally. Building now..."

            $scriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
            $projectRoot = Split-Path -Parent $scriptDir
            $dockerfilePath = Join-Path $projectRoot "Dockerfile.sandbox"

            docker build -f $dockerfilePath -t $imageTag $projectRoot

            if ($LASTEXITCODE -eq 0) {
                Write-Host "${GREEN}Build successful. Pushing to ACR...${RESET}"
                docker push $imageTag
                if ($LASTEXITCODE -eq 0) {
                    Write-Host "${GREEN}Image successfully built and pushed!${RESET}"
                } else {
                    Write-Host "${RED}Docker push failed${RESET}"
                }
            } else {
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
            if ($confirmation -notmatch "^(yes|y)$") {
                Write-Host "Destruction cancelled."
                Pop-Location
                exit 0
            }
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
    
    default {
        Write-Host "${YELLOW}Usage:${RESET}"
        Write-Host "  Deploy infrastructure:"
        Write-Host "    .\deploy_and_cleanup.ps1 -Action deploy"
        Write-Host "    .\deploy_and_cleanup.ps1 -Action deploy -Auto  # Skip confirmation"
        Write-Host ""
        Write-Host "  Destroy all resources:"
        Write-Host "    .\deploy_and_cleanup.ps1 -Action destroy"
        Write-Host "    .\deploy_and_cleanup.ps1 -Action destroy -Auto  # Skip confirmation"
        Write-Host ""
        Write-Host "  Other options:"
        Write-Host "    .\deploy_and_cleanup.ps1 -Action plan    # Show deployment plan"
        Write-Host "    .\deploy_and_cleanup.ps1 -Action status  # Show current state"
        Write-Host ""
        Write-Host "  With specific subscription:"
        Write-Host "    .\deploy_and_cleanup.ps1 -Action deploy -Subscription 'your-sub-id'"
    }
}

Pop-Location
