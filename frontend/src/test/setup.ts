// Vitest global setup — adds jest-dom matchers (toBeInTheDocument, …) and
// resets mocks between tests.
import '@testing-library/jest-dom';
import { afterEach, vi } from 'vitest';

afterEach(() => {
  vi.clearAllMocks();
});
