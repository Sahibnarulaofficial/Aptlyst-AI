import * as React from 'react';
import { cn } from '@/lib/utils';

export interface TextareaProps extends React.TextareaHTMLAttributes<HTMLTextAreaElement> {
  error?: boolean;
}

export const Textarea = React.forwardRef<HTMLTextAreaElement, TextareaProps>(
  ({ className, error = false, ...props }, ref) => (
    <textarea
      ref={ref}
      aria-invalid={error || undefined}
      className={cn(
        'flex min-h-[88px] w-full rounded-md border bg-surface-elevated px-3 py-2 text-sm leading-5 text-ink',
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
Textarea.displayName = 'Textarea';
