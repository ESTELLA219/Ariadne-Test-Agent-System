import { expect, type Page } from '@playwright/test';

export async function addTodo(page: Page, text: string): Promise<void> {
  const input = page
    .getByPlaceholder('What needs to be done?')
    .or(page.getByLabel('What needs to be done?'))
    .first();
  await expect(input).toBeVisible();
  await input.fill(text);
  await page.keyboard.press('Enter');
  await expect(todoItem(page, text)).toBeVisible();
}

export async function completeTodo(page: Page, text: string): Promise<void> {
  const item = todoItem(page, text);
  await expect(item).toBeVisible();
  const checkbox = item.locator('input.toggle, input[type="checkbox"]').first();
  await checkbox.check({ force: true });
  await expect(checkbox).toBeChecked();
}

export async function expectTodoCount(page: Page, count: number): Promise<void> {
  const unit = count === 1 ? 'item' : 'items';
  await expect(page.locator('.todo-count')).toContainText(`${count} ${unit} left`);
}

function todoItem(page: Page, text: string) {
  return page.locator('.todo-list li').filter({ hasText: text }).first();
}

