import { expect, test } from '@playwright/test';
import { selectOptionByLabel } from './helpers';

test('select helper finds an unnamed combobox beside its visible field label', async ({ page }) => {
  await page.setContent(`
    <main>
      <section class="ticket-field">
        <div>选择景点 景点 *</div>
        <div id="spot" role="combobox" tabindex="0" style="width:120px;height:24px"></div>
      </section>
      <div id="options" role="listbox" hidden>
        <div role="option">花海世界</div>
      </div>
      <script>
        const spot = document.querySelector('#spot');
        const options = document.querySelector('#options');
        spot.addEventListener('click', () => { options.hidden = false; });
        options.querySelector('[role="option"]').addEventListener('click', (event) => {
          spot.textContent = event.currentTarget.textContent;
          options.hidden = true;
          document.body.dataset.selected = event.currentTarget.textContent;
        });
      </script>
    </main>
  `);


  await selectOptionByLabel(page, { label: '景点', option: '花海世界', timeout: 1000 });

  await expect(page.locator('body')).toHaveAttribute('data-selected', '花海世界');
});
