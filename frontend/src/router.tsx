import type { QueryClient } from '@tanstack/react-query';
import {
  Outlet, createRootRouteWithContext, createRoute, createRouter, lazyRouteComponent, redirect, type RouterHistory,
} from '@tanstack/react-router';
import { RouteError, RoutePending } from '@/components/route-states';
import { session } from '@/features/auth/session';
import { parseSources, sourcesParam } from '@/features/chats/sources-logic';
import { isStage } from '@/features/leads/passport-logic';
import { AppShell } from '@/layouts/app-shell';
import type { LeadStage } from '@/lib/types';
import { positiveInt } from '@/lib/utils';

export interface RouterContext { queryClient: QueryClient }

export interface LoginSearch { returnUrl?: string }
/**
 * `/chats?id=5&q=анна&persona=2&source=whatsapp,instagram`: the open chat and the list's filters
 * (they survive opening a chat). `source` is normalized by `sourcesParam`.
 */
export interface ChatsSearch { id?: number; q?: string; persona?: number; source?: string }

/** Only same-app paths are allowed as a post-login target (no open redirect). */
export function safeReturnUrl(value: unknown): string | undefined {
  return typeof value === 'string' && value.startsWith('/') && !value.startsWith('//') && !value.startsWith('/login')
    ? value
    : undefined;
}

export function parseLoginSearch(s: Record<string, unknown>): LoginSearch {
  const returnUrl = safeReturnUrl(s.returnUrl);
  return returnUrl ? { returnUrl } : {};
}

/** A search text from the address: `?q=123` arrives as a number, an empty one is dropped. */
export function searchText(value: unknown): string | undefined {
  const text = typeof value === 'string' || typeof value === 'number' ? String(value).trim() : '';
  return text || undefined;
}

/** The text search and persona filter shared by chats and leads. */
function parseFilters(s: Record<string, unknown>): { q?: string; persona?: number } {
  const q = searchText(s.q);
  const persona = positiveInt(s.persona);
  return { ...(q ? { q } : {}), ...(persona ? { persona } : {}) };
}

export function parseChatsSearch(s: Record<string, unknown>): ChatsSearch {
  const id = positiveInt(s.id);
  const source = sourcesParam(parseSources(s.source));
  return { ...(id ? { id } : {}), ...parseFilters(s), ...(source ? { source } : {}) };
}

/** `/leads?q=анна&persona=2&stage=hot`: the filters live in the address (a link may preselect them). */
export interface LeadsSearch { q?: string; persona?: number; stage?: LeadStage }

export function parseLeadsSearch(s: Record<string, unknown>): LeadsSearch {
  return { ...parseFilters(s), ...(isStage(s.stage) ? { stage: s.stage } : {}) };
}

const rootRoute = createRootRouteWithContext<RouterContext>()({
  component: Outlet,
  errorComponent: RouteError,
});

const loginRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: '/login',
  validateSearch: parseLoginSearch,
  component: lazyRouteComponent(() => import('@/features/auth/login-page'), 'LoginPage'),
});

const webCallRoute = createRoute({
  getParentRoute: () => rootRoute,
  path: '/video-call',
  component: lazyRouteComponent(() => import('@/features/web-call/page'), 'WebCallPage'),
});

/** Signed-in layout: restores the cookie session once, otherwise sends to /login with returnUrl. */
const appRoute = createRoute({
  getParentRoute: () => rootRoute,
  id: '_app',
  beforeLoad: async ({ location }) => {
    if (!(await session.restore())) {
      throw redirect({ to: '/login', search: { returnUrl: location.href } });
    }
  },
  component: AppShell,
});

const indexRoute = createRoute({
  getParentRoute: () => appRoute,
  path: '/',
  beforeLoad: () => {
    throw redirect({ to: '/chats' });
  },
});

const chatsRoute = createRoute({
  getParentRoute: () => appRoute,
  path: '/chats',
  validateSearch: parseChatsSearch,
  component: lazyRouteComponent(() => import('@/features/chats/chats-page'), 'ChatsPage'),
});

const personasRoute = createRoute({
  getParentRoute: () => appRoute,
  path: '/personas',
  component: lazyRouteComponent(() => import('@/features/persona/personas-page'), 'PersonasPage'),
});

const personaRoute = createRoute({
  getParentRoute: () => appRoute,
  path: '/personas/$personaId',
  component: lazyRouteComponent(() => import('@/features/persona/persona-page'), 'PersonaPage'),
});

const leadsRoute = createRoute({
  getParentRoute: () => appRoute,
  path: '/leads',
  validateSearch: parseLeadsSearch,
  component: lazyRouteComponent(() => import('@/features/leads/leads-page'), 'LeadsPage'),
});

const leadRoute = createRoute({
  getParentRoute: () => appRoute,
  path: '/leads/$clientId',
  component: lazyRouteComponent(() => import('@/features/leads/lead-page'), 'LeadPage'),
});

const dimaPreviewRoute = createRoute({
  getParentRoute: () => appRoute,
  path: '/preview/dima',
  component: lazyRouteComponent(() => import('@/features/persona/dima-preview-page'), 'DimaPreviewPage'),
});

/** Old addresses of the single-persona dashboard keep working. */
const oldPersonaRoute = createRoute({
  getParentRoute: () => appRoute,
  path: '/persona',
  beforeLoad: () => {
    throw redirect({ to: '/personas' });
  },
});

const oldClientsRoute = createRoute({
  getParentRoute: () => appRoute,
  path: '/clients',
  beforeLoad: () => {
    throw redirect({ to: '/leads', search: {} });
  },
});

const oldClientRoute = createRoute({
  getParentRoute: () => appRoute,
  path: '/clients/$clientId',
  beforeLoad: ({ params }) => {
    throw redirect({ to: '/leads/$clientId', params: { clientId: params.clientId } });
  },
});

/** Unknown paths go to the chats (after the auth check). */
const fallbackRoute = createRoute({
  getParentRoute: () => appRoute,
  path: '$',
  beforeLoad: () => {
    throw redirect({ to: '/chats' });
  },
});

export const routeTree = rootRoute.addChildren([
  loginRoute,
  webCallRoute,
  appRoute.addChildren([
    indexRoute, chatsRoute, personasRoute, personaRoute, leadsRoute, leadRoute, oldPersonaRoute, oldClientsRoute,
    oldClientRoute, dimaPreviewRoute, fallbackRoute,
  ]),
]);

const TITLES: Record<string, string> = { login: 'Вход', chats: 'Чаты', personas: 'Персонажи', leads: 'Лиды' };

export function titleFor(pathname: string): string {
  const section = TITLES[pathname.split('/')[1] ?? ''];
  return section ? `${section} — Sim` : 'Sim';
}

export function createAppRouter(queryClient: QueryClient, history?: RouterHistory) {
  return createRouter({
    routeTree,
    history,
    context: { queryClient },
    defaultPreload: 'intent',
    defaultPendingComponent: RoutePending,
    defaultPendingMs: 250,
    scrollRestoration: true,
  });
}

declare module '@tanstack/react-router' {
  interface Register {
    router: ReturnType<typeof createAppRouter>;
  }
}
