import type { Metadata } from 'next';
import { Inter, JetBrains_Mono } from 'next/font/google';
import './globals.css';

const inter = Inter({
  subsets: ['latin'],
  weight: ['400', '500', '600'],
  variable: '--font-inter',
  display: 'swap',
});

const jetbrainsMono = JetBrains_Mono({
  subsets: ['latin'],
  weight: ['400', '500'],
  variable: '--font-jetbrains-mono',
  display: 'swap',
});

export const metadata: Metadata = {
  title: 'Aptlyst AI',
  description: 'Embeddable AI chatbots for businesses',
};

/**
 * Root layout — only sets up html/body and webfont variables.
 * Sidebar and MobileNav live in the (app) group layout so auth and embed routes stay isolated.
 */
export default function RootLayout({ children }: { children: React.ReactNode }) {
  return (
    <html lang="en" className={`${inter.variable} ${jetbrainsMono.variable} dark`}>
      <body className="font-sans bg-canvas text-ink antialiased">
        {children}
      </body>
    </html>
  );
}
