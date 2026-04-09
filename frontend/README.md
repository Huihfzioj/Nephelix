# Nephelix Frontend

A modern React + TypeScript + Tailwind CSS frontend for the Nephelix code-to-cloud analysis pipeline.

## Overview

Nephelix is an automated infrastructure analysis and code-to-cloud pipeline that:

1. **Analyzes code** - Detects architecture type, languages, frameworks, and dependencies
2. **Scans security** - Runs Trivy (CVEs), Semgrep (patterns), and optional Joern (deep analysis)
3. **Tests quality** - Executes existing tests and generates new tests
4. **Generates IaC** - Creates Terraform, Kubernetes, Helm Chart configurations
5. **Validates infrastructure** - Scans generated IaC for security and compliance
6. **Human approval** - Allows review before deployment
7. **Observability** - Sets up monitoring and logging
8. **Cost analysis** - Estimates infrastructure costs

## Getting Started

### Prerequisites

- Node.js 18+
- npm or yarn
- Backend API running on `http://localhost:8000`

### Installation

```bash
# Install dependencies
npm install

# Create .env file
cp .env.example .env

# Update VITE_API_URL if backend is on a different host
```

### Development

```bash
# Start dev server (http://localhost:3000)
npm run dev

# Check for TypeScript errors
npx tsc --noEmit

# Run tests
npm test
```

### Production Build

```bash
npm run build
npm run preview
```

## Project Structure

```
frontend/
├── src/
│   ├── api/              # API client functions
│   ├── components/
│   │   ├── layout/       # Main layout, navbar, sidebar
│   │   └── ui/           # Reusable UI components
│   ├── hooks/            # Custom React hooks
│   ├── pages/            # Page components
│   ├── store/            # Zustand state management
│   ├── types/            # TypeScript type definitions
│   ├── App.tsx           # Main app component
│   ├── main.tsx          # Entry point
│   └── index.css         # Global styles
├── vite.config.ts        # Vite configuration
├── tailwind.config.ts    # Tailwind CSS configuration
├── tsconfig.json         # TypeScript configuration
└── package.json          # Dependencies
```

## Pages

- **Dashboard** (`/`) - View all pipeline runs
- **New Pipeline** (`/new-deployment`) - Start a new analysis
- **Pipeline Status** (`/pipeline/:runId`) - Monitor pipeline progress
- **Audit Report** (`/audit/:runId`) - View security findings
- **IaC Viewer** (`/iac/:runId`) - View generated infrastructure code
- **Cost Dashboard** (`/costs/:runId`) - View cost estimates
- **Observability** (`/observability/:runId`) - View alerting and monitoring

## API Integration

The frontend communicates with the FastAPI backend at `{VITE_API_URL}`:

### Endpoints

- `POST /pipeline/run` - Start a new pipeline
- `GET /pipeline/status/{run_id}` - Get pipeline status
- `GET /pipeline/terraform/{run_id}` - Download Terraform code
- `POST /pipeline/approval/{run_id}` - Approve/reject at approval gate
- `GET /health` - Health check

## Key Features

### Real-time Pipeline Monitoring

Polls `/api/v1/pipeline/status/{run_id}` every 2 seconds to show:
- Current stage
- Architecture analysis
- Security summary
- Pipeline progress

### State Management

Uses **Zustand** for simple, lightweight state management:
- Pipeline runs store
- Simple actions for adding/updating runs

### UI Components

Built with **Tailwind CSS** and custom React components:
- `Button` - Variants: primary, secondary, danger, ghost
- `Card` - Container component
- `Badge` - Status badges with color variants
- `Modal` - Approval gates
- `Table` - Data display
- `Spinner` - Loading indicator

### Type Safety

Full TypeScript support with:
- API response types
- Component prop types
- Store types

## Environment Variables

Create a `.env` file (or use `.env.local` for local overrides):

```
VITE_API_URL=http://localhost:8000/api/v1
```

## Docker

Build and run the frontend in Docker:

```bash
# Build image
docker build -t nephelix-frontend .

# Run container
docker run -p 3000:3000 nephelix-frontend

# With custom API URL
docker run -p 3000:3000 \
  -e VITE_API_URL=http://api.example.com/api/v1 \
  nephelix-frontend
```

## Development

### Adding a New Page

1. Create a new file in `src/pages/YourPage.tsx`
2. Add route to `App.tsx`
3. Use `usePipeline()` hook for data fetching

### Adding UI Components

1. Create component in `src/components/ui/ComponentName.tsx`
2. Export from `src/components/ui/`
3. Use Tailwind classes for styling

### State Management

To add state:

```typescript
import { create } from 'zustand';

export const useYourStore = create((set, get) => ({
  // state
  value: null,

  // actions
  setValue: (value) => set({ value }),
}));
```

## Styling

All styling uses **Tailwind CSS**. Custom styles in `App.css` for animations and layouts.

## Testing

```bash
# Run tests
npm test

# Run with UI
npm run test:ui
```

## Build & Deployment

### Vite Build

```bash
npm run build
# Output in dist/
```

### Deployment Options

1. **Static hosting** (Vercel, Netlify, S3)
2. **Docker container** (provided)
3. **Node.js server** with `serve` or similar

## Troubleshooting

### API Connection Issues

- Check `VITE_API_URL` in `.env`
- Verify backend is running on that URL
- Check CORS settings on backend

### TypeScript Errors

```bash
npx tsc --noEmit
```

### Build Failures

```bash
# Clear cache
rm -rf node_modules dist
npm install
npm run build
```

## License

MIT

## Support

For issues or questions, refer to the main Nephelix project repository.
