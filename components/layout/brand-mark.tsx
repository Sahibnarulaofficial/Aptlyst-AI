import Link from 'next/link';

/** Flat Aptlyst AI brand mark — no glows, no gradients, no sparkle tiles. */
export function BrandMark({ href = '/dashboard' }: { href?: string }) {
  return (
    <Link
      href={href}
      className="inline-flex items-center gap-2.5 rounded-md focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-sand focus-visible:ring-offset-2 focus-visible:ring-offset-sidebar"
    >
      <span
        className="flex h-7 w-7 shrink-0 items-center justify-center rounded-md bg-crimson text-cream"
        aria-hidden="true"
      >
        <svg viewBox="0 0 16 16" fill="none" className="h-4 w-4">
          <path
            d="M8 2.25 13 13.5H10.9L9.85 11H6.15L5.1 13.5H3L8 2.25Z"
            fill="currentColor"
          />
          <path d="M6.85 9.25H9.15L8 6.45L6.85 9.25Z" fill="#8E1616" />
        </svg>
      </span>
      <span className="text-[15px] font-medium leading-none tracking-[-0.01em] text-cream">
        Aptlyst AI
      </span>
    </Link>
  );
}
