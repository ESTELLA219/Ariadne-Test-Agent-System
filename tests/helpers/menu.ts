import { expect, type Locator, type Page } from '@playwright/test';
import { firstVisible, resolveLocator, type LocatorCandidateSource } from './locator';
import { expectPageOrPanelContains } from './content';
import { dismissObstructiveOverlays } from './overlay';
import { displayTextExactPattern } from './textMatching';
import { clickTextAndMaybeSwitchPage } from './interaction';

export type SidebarTargetOptions = {
  name: string;
  preferredRole?: string;
  exact?: boolean;
  scope?: 'sidebar' | string;
  parentName?: string;
  expectedChild?: string;
  expectedUrlContains?: string;
  expectedText?: string;
  timeout?: number;
};

type SidebarSourceConstraints = {
  requireExpandable?: boolean;
};

const SIDEBAR_SELECTOR = [
  'aside',
  '[role="navigation"]',
  '[aria-label*="sidebar" i]',
  '[aria-label*="侧" i]',
  '.sidebar',
  '.side-menu',
  '.el-aside',
  '.el-menu',
  '.ant-layout-sider',
  '.ant-menu',
].join(', ');

// Printing may open Chrome's native print preview, which is not a Playwright
// Page and therefore cannot be located or clicked like an ordinary menu item.
// Route all print-labelled menu actions through the shared print-aware helper.
const PRINT_MENU_ACTION_PATTERN =
  /print|printed|ticket\s*print|issue\s*print|打印|出票|票据打印/i;

export async function clickMenuItem(page: Page, text: string, timeout = 60000): Promise<void> {
  if (PRINT_MENU_ACTION_PATTERN.test(text)) {
    await clickTextAndMaybeSwitchPage(page, text, { timeout });
    return;
  }
  const displayExactPattern = displayTextExactPattern(text);
  const target = await firstVisible(
    [
      page.getByRole('menuitem', { name: displayExactPattern }),
      page.getByRole('button', { name: displayExactPattern }),
      page.getByRole('link', { name: displayExactPattern }),
      page.getByText(displayExactPattern),
    ],
    `menu item "${text}"`,
    { timeout },
  );
  await clickWithOverlayRetry(page, target, timeout);
}

export async function expandSidebarGroup(
  page: Page,
  targetOrText: string | SidebarTargetOptions,
  legacyTimeout = 45000,
): Promise<void> {
  const options = normalizeSidebarOptions(targetOrText, legacyTimeout);
  const sidebar = page.locator(SIDEBAR_SELECTOR);
  const target = await resolveLocator(sidebarSources(
    sidebar,
    options,
    true,
    options.expectedChild ? { requireExpandable: true } : {},
  ), {
    timeout: options.timeout,
    failureStage: 'expand_sidebar_group',
    semanticTarget: {
      type: 'sidebar-group',
      name: options.name,
      preferred_role: options.preferredRole,
      scope: options.scope,
    },
    currentUrl: page.url(),
    recommendedRepair: 'use_exact_visible_menuitem_in_sidebar',
  });

  const expanded = await target.getAttribute('aria-expanded').catch(() => null);
  const childAlreadyVisible = options.expectedChild
    ? await hasUniqueVisibleSidebarTarget(sidebar, options.expectedChild, options.name)
    : false;
  if (expanded !== 'true' && !childAlreadyVisible) {
    await clickWithOverlayRetry(page, target, options.timeout);
  }
  if (options.expectedChild) {
    const childIsScopedToParent = await hasUniqueVisibleSidebarTarget(
      sidebar,
      options.expectedChild,
      options.name,
    );
    await resolveLocator(sidebarSources(sidebar, {
      ...options,
      name: options.expectedChild,
      // Preserve legacy flat sidebars only when their child label is globally
      // unique. Same-name parent/child menus stay constrained to the parent.
      parentName: childIsScopedToParent ? options.name : undefined,
      expectedChild: undefined,
    }), {
      timeout: options.timeout,
      failureStage: 'expand_sidebar_group_postcondition',
      semanticTarget: {
        type: 'sidebar-item',
        name: options.expectedChild,
        scope: options.scope,
      },
      currentUrl: page.url(),
      recommendedRepair: 'verify_child_menu_name_or_expansion_state',
    });
  }
}

export async function clickSidebarItem(
  page: Page,
  targetOrText: string | SidebarTargetOptions,
  legacyTimeout = 45000,
): Promise<void> {
  const options = normalizeSidebarOptions(targetOrText, legacyTimeout);
  const sidebar = page.locator(SIDEBAR_SELECTOR);
  const target = await resolveLocator(sidebarSources(sidebar, options), {
    timeout: options.timeout,
    failureStage: 'click_sidebar_item',
    semanticTarget: {
      type: 'sidebar-item',
      name: options.name,
      preferred_role: options.preferredRole,
      scope: options.scope,
    },
    currentUrl: page.url(),
    recommendedRepair: 'use_exact_visible_menuitem_or_link_in_sidebar',
  });
  await clickWithOverlayRetry(page, target, options.timeout);
  if (options.expectedUrlContains) {
    await expect(page).toHaveURL(new RegExp(escapeRegExp(options.expectedUrlContains)), {
      timeout: options.timeout,
    });
  }
  if (options.expectedText) {
    await expectPageOrPanelContains(page, options.expectedText, { timeout: options.timeout });
  }
}

function normalizeSidebarOptions(
  targetOrText: string | SidebarTargetOptions,
  legacyTimeout: number,
): Required<Pick<SidebarTargetOptions, 'name' | 'preferredRole' | 'exact' | 'scope' | 'timeout'>> &
  Omit<SidebarTargetOptions, 'name' | 'preferredRole' | 'exact' | 'scope' | 'timeout'> {
  if (typeof targetOrText === 'string') {
    return {
      name: targetOrText,
      preferredRole: 'menuitem',
      exact: true,
      scope: 'sidebar',
      timeout: legacyTimeout,
    };
  }
  return {
    ...targetOrText,
    name: targetOrText.name.trim(),
    preferredRole: targetOrText.preferredRole || 'menuitem',
    exact: targetOrText.exact ?? true,
    scope: targetOrText.scope || 'sidebar',
    parentName: targetOrText.parentName?.trim() || undefined,
    timeout: targetOrText.timeout ?? legacyTimeout,
  };
}

function sidebarSources(
  sidebar: Locator,
  options: ReturnType<typeof normalizeSidebarOptions>,
  includeButton = false,
  constraints: SidebarSourceConstraints = {},
): LocatorCandidateSource[] {
  const role = options.preferredRole === 'treeitem' ? 'treeitem' : 'menuitem';
  const parentName = options.parentName?.trim();
  const matches = constraints.requireExpandable
    ? isExpandableSidebarGroup
    : parentName
      ? (candidate: Locator) => isSidebarChildOfNamedGroup(candidate, parentName)
      : undefined;
  const source = (locator: Locator, strategy: string): LocatorCandidateSource => ({
    locator,
    strategy,
    preferredRole: role,
    exact: options.exact,
    scope: options.scope,
    sourceId: 'sidebar',
    matches,
  });
  const nameMatcher = options.exact ? displayTextExactPattern(options.name) : options.name;
  const sources: LocatorCandidateSource[] = [
    source(sidebar.getByRole(role, { name: nameMatcher, exact: options.exact ? undefined : false }), `${role}+accessible-name`),
    source(sidebar.getByRole('link', { name: nameMatcher, exact: options.exact ? undefined : false }), 'link+accessible-name'),
  ];
  if (includeButton) {
    sources.push(source(
      sidebar.getByRole('button', { name: nameMatcher, exact: options.exact ? undefined : false }),
      'button+accessible-name',
    ));
  }
  sources.push(source(
    sidebar.getByText(nameMatcher, { exact: options.exact ? undefined : false }),
    options.exact ? 'scoped-exact-text' : 'scoped-fuzzy-text',
  ));
  return sources;
}

async function hasUniqueVisibleSidebarTarget(
  sidebar: Locator,
  name: string,
  parentName?: string,
): Promise<boolean> {
  const candidates = sidebar.getByText(displayTextExactPattern(name));
  const count = await candidates.count().catch(() => 0);
  let visible = 0;
  for (let index = 0; index < count; index += 1) {
    const candidate = candidates.nth(index);
    if (
      (!parentName || await isSidebarChildOfNamedGroup(candidate, parentName))
      && await candidate.isVisible().catch(() => false)
    ) {
      visible += 1;
    }
  }
  return visible === 1;
}

async function isExpandableSidebarGroup(locator: Locator): Promise<boolean> {
  return locator.evaluate((node) => {
    const isSubmenuContainer = (element: Element): boolean => {
      const tag = element.tagName.toLowerCase();
      const className = String(element.getAttribute('class') || '');
      return tag === 'ul'
        || tag === 'ol'
        || element.getAttribute('role') === 'menu'
        || element.getAttribute('role') === 'tree'
        || /(?:^|\s)(?:el-menu|ant-menu|submenu|sub-menu)(?:\s|$)/.test(className);
    };
    const hasDirectSubmenu = (element: Element | null): boolean => Boolean(
      element && Array.from(element.children).some(isSubmenuContainer),
    );
    const element = node as Element;
    return element.hasAttribute('aria-expanded')
      || element.hasAttribute('aria-controls')
      || hasDirectSubmenu(element)
      || hasDirectSubmenu(element.parentElement);
  });
}

async function isSidebarChildOfNamedGroup(locator: Locator, parentName: string): Promise<boolean> {
  return locator.evaluate((node, expectedParentName) => {
    const normalize = (value: string | null | undefined): string => String(value || '')
      .replace(/\s+/g, '')
      .toLocaleLowerCase();
    const isSubmenuContainer = (element: Element): boolean => {
      const tag = element.tagName.toLowerCase();
      const className = String(element.getAttribute('class') || '');
      return tag === 'ul'
        || tag === 'ol'
        || element.getAttribute('role') === 'menu'
        || element.getAttribute('role') === 'tree'
        || /(?:^|\s)(?:el-menu|ant-menu|submenu|sub-menu)(?:\s|$)/.test(className);
    };
    const hasDirectSubmenu = (element: Element): boolean =>
      Array.from(element.children).some(isSubmenuContainer);
    const ownGroupLabel = (element: Element): string => {
      const accessible = element.getAttribute('aria-label') || element.getAttribute('title');
      if (accessible) {
        return normalize(accessible);
      }
      const directText = Array.from(element.childNodes)
        .filter((child) => child.nodeType === Node.TEXT_NODE || !isSubmenuContainer(child as Element))
        .map((child) => child.textContent || '')
        .join(' ');
      return normalize(directText);
    };

    const target = node as Element;
    const expected = normalize(expectedParentName);
    let group = target.parentElement;
    while (group) {
      if (hasDirectSubmenu(group) && ownGroupLabel(group) === expected) {
        let branch = target;
        while (branch.parentElement && branch.parentElement !== group) {
          branch = branch.parentElement;
        }
        return branch.parentElement === group && isSubmenuContainer(branch);
      }
      group = group.parentElement;
    }
    return false;
  }, parentName);
}

function escapeRegExp(value: string): string {
  return value.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
}

async function clickWithOverlayRetry(page: Page, target: Locator, timeout: number): Promise<void> {
  await dismissObstructiveOverlays(page);
  const firstAttemptTimeout = Math.min(timeout, 3000);
  const retryTimeout = Math.min(timeout, 10000);
  try {
    await target.click({ timeout: firstAttemptTimeout });
  } catch {
    await dismissObstructiveOverlays(page);
    await target.click({ timeout: retryTimeout });
  }
}
