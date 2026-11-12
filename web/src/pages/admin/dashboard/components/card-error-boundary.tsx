// SPDX-FileCopyrightText: 2026 Deepesh Kumar <akadeepesh1710@gmail.com>
// SPDX-License-Identifier: Apache-2.0

import type { ReactNode } from "react";
import { ErrorBoundary } from "@/components/shared/error-boundary";
import { ErrorState } from "@/components/shared/error-state";
import { Button } from "@/components/ui/button";

interface CardErrorBoundaryProps {
  /**
   * Pass a function for cards written inline in a tab. It is called inside the boundary, so an
   * error while building the card's JSX is caught here instead of taking down the whole tab.
   */
  children: ReactNode | (() => ReactNode);
  /** Layout classes for the fallback, so it takes the card's place in the grid (e.g. `lg:col-span-2`). */
  className?: string;
  /** Small fallback for stat cards, where the full error state would stretch the row. */
  compact?: boolean;
}

function InlineCard({ render }: { render: () => ReactNode }) {
  return render();
}

/** Stops one dashboard card or tab that throws while rendering from taking down the whole page. */
export function CardErrorBoundary({ children, className, compact }: CardErrorBoundaryProps) {
  return (
    <ErrorBoundary
      fallback={({ reset }) =>
        compact ? (
          <div className="flex min-w-0 flex-col items-start justify-center gap-2 bg-card px-5 py-4">
            <p className="text-2xs text-muted-foreground">Failed to load.</p>
            <Button variant="outline" size="sm" onClick={reset}>
              Retry
            </Button>
          </div>
        ) : (
          <div className={className}>
            <ErrorState message="This section failed to load." onRetry={reset} />
          </div>
        )
      }
    >
      {typeof children === "function" ? <InlineCard render={children} /> : children}
    </ErrorBoundary>
  );
}
