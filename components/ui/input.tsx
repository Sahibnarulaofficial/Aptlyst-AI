import * as React from 'react';
import { cn } from '@/lib/utils';

export interface InputProps extends React.InputHTMLAttributes<HTMLInputElement> {
  error?: boolean;
}

export const Input = React.forwardRef<HTMLInputElement, InputProps>(
  ({ className, type = 'text', error = false, ...props }, ref) => (
    <input
      ref={ref}
      type={type}
      aria-invalid={error || undefined}
      className={cn(
        'flex h-9 w-full rounded-md border bg-surface-elevated px-3 py-1.5 text-sm text-ink',
        'placeholder:text-ink-muted',
        'transition-[border-color,background-color] duration-150 ease-[var(--aptlyst-ease)]',
        'focus-visible:outline-none focus-visible:border-sand focus-visible:ring-1 focus-visible:ring-sand',
        'disabled:cursor-not-allowed disabled:opacity-50',
        error ? 'border-danger focus-visible:border-danger focus-visible:ring-danger' : 'border-border-subtle hover:border-border-strong',
        className,
      )}
      {...props}
    />
  ),
);
Input.displayName = 'Input';
