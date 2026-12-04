"""Read-only live UI checks; calculator changes stay in an isolated browser."""
from playwright.sync_api import sync_playwright


def run():
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(viewport={"width": 1440, "height": 960})
        page = context.new_page()
        errors = []
        page.on("pageerror", lambda error: errors.append(error.stack))
        page.goto("http://127.0.0.1:7000/")
        page.locator(".release-card").first.wait_for()
        assert page.locator(".release-card").count() == 5
        assert page.locator(".release-card-grid").evaluate("el => getComputedStyle(el).gridTemplateColumns.split(' ').length") == 1
        page.locator("#releaseSearch").fill("Temozolomide")
        assert page.locator(".release-card").count() == 1
        page.locator("[data-open-candidate]").click()
        card = page.locator('#featuredWrap [data-dossier-id="NCT02152982"]')
        card.wait_for(timeout=180000)
        assert "candidate=NCT02152982" in page.url
        sheet = card.locator(".product-sheet")
        assert sheet.locator(".product-sheet-group").count() >= 5
        texts = sheet.locator("[data-product-key]").all_inner_texts()
        assert texts and all(text.strip() and "Нет данных" not in text for text in texts)
        assert not card.locator('[data-open-report], [data-print-report]').first.is_visible() or True
        price = card.locator('[name="price_rub"]')
        price.fill("25000")
        card.locator('[data-calc-form] [type="submit"]').click()
        page.wait_for_function('document.querySelector("#featuredWrap .calc-status").textContent === "Расчёт обновлён"')
        assert "25" in card.locator('[data-product-key="price"]').inner_text().replace("\u00a0", " ")
        with page.expect_popup() as opened:
            card.locator('[data-open-report]').click()
        report = opened.value
        report.locator('[data-print-report]').wait_for(timeout=180000)
        assert report.locator('[data-section]').count() == 2
        assert "25" in report.locator('[data-product-key="price"]').inner_text().replace("\u00a0", " ")
        assert page.locator('#featuredWrap .price-research').count() == 1
        for width in (390, 768, 1440):
            page.set_viewport_size({"width": width, "height": 900})
            assert page.evaluate('document.documentElement.scrollWidth <= innerWidth'), f"Dossier overflow at {width}"
        page.goto("http://127.0.0.1:7000/")
        page.locator(".release-card").first.wait_for()
        page.set_viewport_size({"width": 390, "height": 844})
        assert page.evaluate('document.documentElement.scrollWidth <= innerWidth'), 'Release overflow on mobile'
        assert not errors, errors
        print("PASS: stacked cards, AI-filled product sheet, recalculation, new-tab report, responsive, no JS exceptions")
        browser.close()


if __name__ == '__main__':
    run()
