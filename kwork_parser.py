"""
Kwork Ads Parser - Автоматизированный сборщик объявлений с биржи Kwork
С фильтрацией и выгрузкой данных в CSV формат.
"""

import asyncio
import csv
import json
import logging
import re
import sys
from dataclasses import dataclass, field, asdict
from datetime import datetime
from pathlib import Path
from typing import Optional, List, Dict, Any

from playwright.async_api import async_playwright, Browser, Page, BrowserContext


@dataclass
class AdData:
    """Модель данных объявления."""
    id_объявления: str = ""
    ссылка: str = ""
    заголовок: str = ""
    категория: str = ""
    цена: str = ""
    срок_выполнения: str = ""
    рейтинг_продавца: str = ""
    количество_отзывов: str = ""
    дата_публикации: str = ""
    полное_описание: str = ""
    статус_обработки: str = "успешно"


@dataclass
class Config:
    """Конфигурация парсера."""
    filters: Dict[str, Any] = field(default_factory=dict)
    parsing: Dict[str, Any] = field(default_factory=dict)
    browser: Dict[str, Any] = field(default_factory=dict)
    output: Dict[str, Any] = field(default_factory=dict)
    selectors: Dict[str, str] = field(default_factory=dict)

    @classmethod
    def from_file(cls, path: str) -> 'Config':
        """Загрузка конфигурации из JSON файла."""
        with open(path, 'r', encoding='utf-8') as f:
            data = json.load(f)
        return cls(
            filters=data.get('filters', {}),
            parsing=data.get('parsing', {}),
            browser=data.get('browser', {}),
            output=data.get('output', {}),
            selectors=data.get('selectors', {})
        )


class KworkParser:
    """Парсер объявлений биржи Kwork."""

    BASE_URL = "https://kwork.ru"

    def __init__(self, config: Config):
        self.config = config
        self.ads: List[AdData] = []
        self.logger = self._setup_logging()
        self.browser: Optional[Browser] = None
        self.context: Optional[BrowserContext] = None
        self.page: Optional[Page] = None

    def _setup_logging(self) -> logging.Logger:
        """Настройка логирования."""
        log_file = self.config.output.get('log_file', 'kwork_parser.log')
        
        logger = logging.getLogger('KworkParser')
        logger.setLevel(logging.INFO)
        
        # Очистка существующих обработчиков
        logger.handlers.clear()
        
        # Файловый обработчик
        file_handler = logging.FileHandler(log_file, encoding='utf-8')
        file_handler.setLevel(logging.DEBUG)
        file_format = logging.Formatter(
            '%(asctime)s - %(name)s - %(levelname)s - %(message)s'
        )
        file_handler.setFormatter(file_format)
        
        # Консольный обработчик
        console_handler = logging.StreamHandler(sys.stdout)
        console_handler.setLevel(logging.INFO)
        console_format = logging.Formatter('%(asctime)s - %(levelname)s - %(message)s')
        console_handler.setFormatter(console_format)
        
        logger.addHandler(file_handler)
        logger.addHandler(console_handler)
        
        return logger

    async def initialize_browser(self):
        """Инициализация браузера."""
        self.logger.info("Инициализация браузера...")
        
        playwright = await async_playwright().start()
        
        browser_config = self.config.browser
        headless = browser_config.get('headless', True)
        user_agent = browser_config.get('user_agent', '')
        viewport_width = browser_config.get('viewport_width', 1920)
        viewport_height = browser_config.get('viewport_height', 1080)
        
        self.browser = await playwright.chromium.launch(
            headless=headless,
            args=[
                '--no-sandbox',
                '--disable-setuid-sandbox',
                '--disable-dev-shm-usage',
                '--disable-accelerated-2d-canvas',
                '--disable-gpu'
            ]
        )
        
        context_options = {
            'viewport': {'width': viewport_width, 'height': viewport_height},
            'user_agent': user_agent,
            'locale': 'ru-RU',
            'timezone_id': 'Europe/Moscow'
        }
        
        self.context = await self.browser.new_context(**context_options)
        self.page = await self.context.new_page()
        
        # Блокировка ненужных ресурсов для ускорения
        await self.page.route("**/*.{png,jpg,jpeg,gif,svg,mp4,webm,woff,woff2,ttf,eot}", 
                              lambda route: route.abort())
        
        self.logger.info("Браузер успешно инициализирован")

    async def close_browser(self):
        """Закрытие браузера."""
        if self.page:
            await self.page.close()
        if self.context:
            await self.context.close()
        if self.browser:
            await self.browser.close()
        self.logger.info("Браузер закрыт")

    def build_search_url(self, page_num: int = 1) -> str:
        """Построение URL поиска с фильтрами."""
        filters = self.config.filters
        query = filters.get('search_query', '')
        category = filters.get('category', '')
        
        url = f"{self.BASE_URL}/freelance"
        
        params = []
        if query:
            params.append(f"keyword={query}")
        if category:
            params.append(f"c={category}")
        
        # Фильтры цены
        min_price = filters.get('min_price', 0)
        max_price = filters.get('max_price', 100000)
        if min_price > 0 or max_price < 100000:
            params.append(f"price[][]={min_price}")
            params.append(f"price[][]={max_price}")
        
        # Пагинация
        if page_num > 1:
            params.append(f"page={page_num}")
        
        if params:
            url += "?" + "&".join(params)
        
        return url

    async def wait_and_retry(self, coro, operation: str, max_retries: int = None):
        """Выполнение операции с повторными попытками."""
        if max_retries is None:
            max_retries = self.config.parsing.get('max_retries', 3)
        
        delay = self.config.parsing.get('delay_between_requests', 1.5)
        
        for attempt in range(max_retries):
            try:
                return await coro
            except Exception as e:
                if attempt == max_retries - 1:
                    self.logger.error(f"Ошибка после {max_retries} попыток при {operation}: {e}")
                    raise
                self.logger.warning(
                    f"Попытка {attempt + 1} не удалась при {operation}: {e}. "
                    f"Повтор через {delay * (attempt + 1)} сек."
                )
                await asyncio.sleep(delay * (attempt + 1))

    async def extract_text(self, selector: str, default: str = "") -> str:
        """Извлечение текста по селектору."""
        selectors = self.config.selectors
        selector_str = selectors.get(selector, '')
        
        if not selector_str:
            return default
        
        try:
            # Пробуем несколько вариантов селектора (разделены запятой)
            for sel in selector_str.split(','):
                sel = sel.strip()
                element = await self.page.query_selector(sel)
                if element:
                    text = await element.inner_text()
                    return text.strip() if text else default
        except Exception as e:
            self.logger.debug(f"Не удалось извлечь текст по селектору {selector}: {e}")
        
        return default

    async def extract_ads_from_page(self) -> List[Dict[str, Any]]:
        """Извлечение списка объявлений со страницы."""
        selectors = self.config.selectors
        ad_card_selector = selectors.get('ad_card', 'div.gig-card')
        
        ads_data = []
        
        try:
            # Ждем загрузки карточек
            await self.page.wait_for_selector(ad_card_selector, timeout=10000)
            
            # Получаем все карточки
            cards = await self.page.query_selector_all(ad_card_selector)
            self.logger.info(f"Найдено {len(cards)} объявлений на странице")
            
            for idx, card in enumerate(cards):
                try:
                    # Извлекаем ссылку
                    link_element = await card.query_selector(selectors.get('ad_link', 'a'))
                    link = await link_element.get_attribute('href') if link_element else ""
                    if link and not link.startswith('http'):
                        link = f"{self.BASE_URL}{link}"
                    
                    # Извлекаем данные из карточки
                    title = ""
                    price = ""
                    rating = ""
                    reviews = ""
                    category = ""
                    delivery = ""
                    publish_date = ""
                    
                    # Заголовок
                    title_elem = await card.query_selector(selectors.get('ad_title', ''))
                    if title_elem:
                        title = (await title_elem.inner_text()).strip()
                    
                    # Цена
                    price_elem = await card.query_selector(selectors.get('ad_price', ''))
                    if price_elem:
                        price = (await price_elem.inner_text()).strip()
                    
                    # Рейтинг
                    rating_elem = await card.query_selector(selectors.get('seller_rating', ''))
                    if rating_elem:
                        rating = (await rating_elem.inner_text()).strip()
                    
                    # Отзывы
                    reviews_elem = await card.query_selector(selectors.get('seller_reviews', ''))
                    if reviews_elem:
                        reviews = (await reviews_elem.inner_text()).strip()
                    
                    # Категория
                    category_elem = await card.query_selector(selectors.get('ad_category', ''))
                    if category_elem:
                        category = (await category_elem.inner_text()).strip()
                    
                    # Срок выполнения
                    delivery_elem = await card.query_selector(selectors.get('delivery_time', ''))
                    if delivery_elem:
                        delivery = (await delivery_elem.inner_text()).strip()
                    
                    # Дата публикации
                    date_elem = await card.query_selector(selectors.get('publish_date', ''))
                    if date_elem:
                        publish_date = (await date_elem.inner_text()).strip()
                    
                    # Генерируем ID из ссылки
                    ad_id = link.split('/')[-1] if link else f"unknown_{idx}"
                    
                    ads_data.append({
                        'id': ad_id,
                        'link': link,
                        'title': title,
                        'category': category,
                        'price': price,
                        'delivery': delivery,
                        'rating': rating,
                        'reviews': reviews,
                        'publish_date': publish_date
                    })
                    
                except Exception as e:
                    self.logger.warning(f"Ошибка при обработке карточки {idx}: {e}")
                    continue
                    
        except Exception as e:
            self.logger.error(f"Ошибка при извлечении объявлений: {e}")
        
        return ads_data

    async def parse_full_description(self, url: str) -> str:
        """Переход по ссылке объявления для получения полного описания."""
        if not self.config.parsing.get('parse_full_description', True):
            return ""
        
        try:
            # Сохраняем текущий URL
            current_url = self.page.url
            
            # Переходим к объявлению
            await self.page.goto(url, timeout=30000, wait_until='domcontentloaded')
            
            # Ждем загрузки описания
            await asyncio.sleep(self.config.parsing.get('delay_between_requests', 1.5))
            
            # Извлекаем описание
            description = await self.extract_text('full_description', '')
            
            # Возвращаемся назад
            await self.page.goto(current_url, timeout=30000, wait_until='domcontentloaded')
            await asyncio.sleep(0.5)
            
            return description
            
        except Exception as e:
            self.logger.warning(f"Не удалось получить полное описание для {url}: {e}")
            return ""

    async def check_captcha_or_block(self) -> bool:
        """Проверка на капчу или блокировку."""
        try:
            page_content = await self.page.content()
            
            # Проверка на типичные признаки блокировки
            block_indicators = [
                'captcha',
                'blocked',
                'заблокирован',
                'проверка безопасности',
                'access denied',
                'too many requests'
            ]
            
            for indicator in block_indicators:
                if indicator.lower() in page_content.lower():
                    return True
            
            return False
        except Exception:
            return False

    async def has_next_page(self) -> bool:
        """Проверка наличия следующей страницы."""
        selectors = self.config.selectors
        next_selector = selectors.get('pagination_next', '')
        
        if not next_selector:
            return False
        
        try:
            for sel in next_selector.split(','):
                elem = await self.page.query_selector(sel.strip())
                if elem:
                    # Проверяем, не заблокирована ли кнопка
                    disabled = await elem.get_attribute('disabled')
                    if not disabled:
                        return True
            return False
        except Exception:
            return False

    async def go_to_next_page(self):
        """Переход на следующую страницу."""
        selectors = self.config.selectors
        next_selector = selectors.get('pagination_next', '')
        
        delay = self.config.parsing.get('delay_between_pages', 2)
        
        try:
            for sel in next_selector.split(','):
                elem = await self.page.query_selector(sel.strip())
                if elem:
                    await elem.click()
                    await asyncio.sleep(delay)
                    return True
            return False
        except Exception as e:
            self.logger.warning(f"Не удалось перейти на следующую страницу: {e}")
            return False

    def apply_filters(self, ad_data: Dict[str, Any]) -> bool:
        """Применение фильтров к объявлению."""
        filters = self.config.filters
        
        # Фильтр по цене
        min_price = filters.get('min_price', 0)
        max_price = filters.get('max_price', 100000)
        
        price_text = ad_data.get('price', '0')
        # Извлекаем числовое значение из цены
        price_match = re.search(r'[\d\s]+', price_text.replace('\xa0', ''))
        price_value = int(price_match.group().replace(' ', '')) if price_match else 0
        
        if price_value < min_price or price_value > max_price:
            return False
        
        # Фильтр по рейтингу
        min_rating = filters.get('seller_min_rating', 0)
        rating_text = ad_data.get('rating', '0')
        rating_match = re.search(r'[\d.,]+', rating_text.replace(',', '.'))
        rating_value = float(rating_match.group()) if rating_match else 0
        
        if rating_value < min_rating:
            return False
        
        # Фильтр по количеству отзывов
        min_reviews = filters.get('seller_min_reviews', 0)
        reviews_text = ad_data.get('reviews', '0')
        reviews_match = re.search(r'[\d\s]+', reviews_text.replace('\xa0', ''))
        reviews_value = int(reviews_match.group().replace(' ', '')) if reviews_match else 0
        
        if reviews_value < min_reviews:
            return False
        
        return True

    async def parse(self):
        """Основной метод парсинга."""
        self.logger.info("=" * 50)
        self.logger.info("Запуск парсера Kwork")
        self.logger.info("=" * 50)
        
        total_ads_needed = self.config.parsing.get('total_ads', 30)
        current_page = 1
        
        await self.initialize_browser()
        
        try:
            while len(self.ads) < total_ads_needed:
                self.logger.info(f"Обработка страницы {current_page}")
                
                # Построение URL
                url = self.build_search_url(current_page)
                self.logger.info(f"URL: {url}")
                
                # Переход на страницу
                await self.wait_and_retry(
                    self.page.goto(url, timeout=30000, wait_until='domcontentloaded'),
                    f"переход на страницу {current_page}"
                )
                
                # Проверка на блокировку
                if await self.check_captcha_or_block():
                    self.logger.error("Обнаружена капча или блокировка!")
                    self.logger.error("Требуется ручное вмешательство. Используйте прокси или уменьшите частоту запросов.")
                    # Приостанавливаем работу и ждем
                    self.logger.info("Ожидание 60 секунд перед повторной попыткой...")
                    await asyncio.sleep(60)
                    continue
                
                # Ждем загрузки контента
                await asyncio.sleep(2)
                
                # Извлечение объявлений
                ads_data = await self.extract_ads_from_page()
                
                if not ads_data:
                    self.logger.warning("Объявления не найдены на странице")
                    break
                
                # Обработка каждого объявления
                for ad_info in ads_data:
                    if len(self.ads) >= total_ads_needed:
                        break
                    
                    # Применение фильтров
                    if not self.apply_filters(ad_info):
                        self.logger.debug(f"Объявление {ad_info['id']} не прошло фильтры")
                        continue
                    
                    # Создание объекта объявления
                    ad = AdData(
                        id_объявления=ad_info['id'],
                        ссылка=ad_info['link'],
                        заголовок=ad_info['title'],
                        категория=ad_info['category'],
                        цена=ad_info['price'],
                        срок_выполнения=ad_info['delivery'],
                        рейтинг_продавца=ad_info['rating'],
                        количество_отзывов=ad_info['reviews'],
                        дата_публикации=ad_info['publish_date']
                    )
                    
                    # Получение полного описания
                    if ad_info['link'] and self.config.parsing.get('parse_full_description', True):
                        self.logger.info(f"Получение описания для объявления {ad.id_объявления}")
                        description = await self.wait_and_retry(
                            self.parse_full_description(ad_info['link']),
                            "получение полного описания"
                        )
                        ad.полное_описание = description
                    
                    self.ads.append(ad)
                    self.logger.info(f"Добавлено объявление {len(self.ads)}/{total_ads_needed}: {ad.заголовок[:50]}...")
                
                # Проверка наличия следующей страницы
                if not await self.has_next_page():
                    self.logger.info("Следующих страниц не найдено")
                    break
                
                # Переход на следующую страницу
                if not await self.go_to_next_page():
                    self.logger.warning("Не удалось перейти на следующую страницу")
                    break
                
                current_page += 1
                
        except Exception as e:
            self.logger.error(f"Критическая ошибка при парсинге: {e}")
            raise
        finally:
            await self.close_browser()
        
        self.logger.info(f"Парсинг завершен. Всего собрано объявлений: {len(self.ads)}")

    def export_to_csv(self):
        """Экспорт данных в CSV файл."""
        output_config = self.config.output
        csv_file = output_config.get('csv_file', 'kwork_ads.csv')
        encoding = output_config.get('encoding', 'utf-8-sig')
        
        # Поля в строгом порядке
        fieldnames = [
            'id_объявления',
            'ссылка',
            'заголовок',
            'категория',
            'цена',
            'срок_выполнения',
            'рейтинг_продавца',
            'количество_отзывов',
            'дата_публикации',
            'полное_описание',
            'статус_обработки'
        ]
        
        try:
            with open(csv_file, 'w', newline='', encoding=encoding) as f:
                writer = csv.DictWriter(f, fieldnames=fieldnames)
                writer.writeheader()
                
                for ad in self.ads:
                    writer.writerow(asdict(ad))
            
            self.logger.info(f"Данные экспортированы в файл: {csv_file}")
            self.logger.info(f"Всего записей: {len(self.ads)}")
            
        except Exception as e:
            self.logger.error(f"Ошибка при экспорте в CSV: {e}")
            raise


async def main():
    """Точка входа."""
    import argparse
    
    parser = argparse.ArgumentParser(description='Парсер объявлений Kwork')
    parser.add_argument(
        '-c', '--config',
        default='config.json',
        help='Путь к файлу конфигурации (по умолчанию: config.json)'
    )
    parser.add_argument(
        '-q', '--query',
        default='',
        help='Поисковый запрос'
    )
    parser.add_argument(
        '--no-description',
        action='store_true',
        help='Не получать полные описания объявлений'
    )
    
    args = parser.parse_args()
    
    # Загрузка конфигурации
    config_path = args.config
    if not Path(config_path).exists():
        print(f"Файл конфигурации не найден: {config_path}")
        sys.exit(1)
    
    config = Config.from_file(config_path)
    
    # Переопределение параметров из командной строки
    if args.query:
        config.filters['search_query'] = args.query
    if args.no_description:
        config.parsing['parse_full_description'] = False
    
    # Создание и запуск парсера
    kwork_parser = KworkParser(config)
    
    try:
        await kwork_parser.parse()
        kwork_parser.export_to_csv()
        print("\n" + "=" * 50)
        print("Парсинг успешно завершен!")
        print(f"Результаты сохранены в: {config.output.get('csv_file', 'kwork_ads.csv')}")
        print(f"Лог файл: {config.output.get('log_file', 'kwork_parser.log')}")
        print("=" * 50)
    except KeyboardInterrupt:
        print("\nПарсинг прерван пользователем")
        kwork_parser.export_to_csv()
    except Exception as e:
        print(f"\nОшибка: {e}")
        sys.exit(1)


if __name__ == '__main__':
    asyncio.run(main())
