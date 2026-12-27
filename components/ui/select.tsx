import * as React from 'react';
import { ChevronDown } from 'lucide-react';
import { cn } from '@/lib/utils';

export interface SelectProps extends React.SelectHTMLAttributes<HTMLSelectElement> {
  error?: boolean;
}

export const Select = React.forwardRef<HTMLSelectElement, SelectProps>(
  ({ className, error = false, children, ...props }, ref) => (
    <div className="relative w-full">
      <select
        ref={ref}
        aria-invalid={error || undefined}
        className={cn(
          'flex h-9 w-full appearance-none rounded-md border bg-surface-elevated pl-3 pr-8 text-sm text-ink',
          'transition-[border-color,background-color] duration-150 ease-[var(--aptlyst-ease)]',
          'focus-visible:outline-none focus-visible:border-sand focus-visible:ring-1 focus-visible:ring-sand',
          'disabled:cursor-not-allowed disabled:opacity-50',
          error ? 'border-danger focus-visible:border-danger focus-visible:ring-danger' : 'border-border-subtle hover:border-border-strong',
          className,
        )}
        {...props}
      >
        {children}
      </select>
      <ChevronDown
        className="pointer-events-none absolute right-2.5 top-1/2 h-4 w-4 -translate-y-1/2 text-ink-muted"
        strokeWidth={1.5}
        aria-hidden="true"
      />
    </div>
  ),
);
Select.displayName = 'Select';
