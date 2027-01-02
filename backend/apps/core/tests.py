from html.parser import HTMLParser
from pathlib import Path
import shutil
import subprocess
from unittest import skipUnless

from django.contrib.auth import get_user_model
from django.contrib.auth.models import AnonymousUser
from django.template.loader import render_to_string
from django.test import RequestFactory, SimpleTestCase, TestCase
from django.urls import reverse

from apps.food.forms import FoodItemForm
from apps.food.models import FoodItem
from apps.food.views import food_item_create
from apps.video_editor.views import project_create
from .views import home
from .owner_test_support import OwnerTestCase

JSC = '/System/Library/Frameworks/JavaScriptCore.framework/Versions/A/Helpers/jsc'
JS_RUNTIME = shutil.which('node') or (JSC if Path(JSC).is_file() else None)


class ShellParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.nav_count = 0
        self.in_nav = False
        self.links = []
        self.mains = []
        self.skips = []
        self.disclosures = 0

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == 'nav' and attrs.get('aria-label') == 'Main navigation':
            self.nav_count += 1
            self.in_nav = True
        elif tag == 'a' and self.in_nav:
            self.links.append(attrs)
        elif tag == 'a' and attrs.get('class') == 'skip-link':
            self.skips.append(attrs)
        elif tag == 'main':
            self.mains.append(attrs)
        elif tag == 'details' and attrs.get('id') == 'platform-disclosure':
            self.disclosures += 1

    def handle_endtag(self, tag):
        if tag == 'nav' and self.in_nav:
            self.in_nav = False


class SharedFoundationPresentationTests(SimpleTestCase):
    def request(self, path):
        request = RequestFactory().get(path)
        request.user = AnonymousUser()
        return request

    def test_home_open_links_have_distinct_names_and_unchanged_destinations(self):
        response = home(self.request('/'))
        for route, name in (
            ('food_today', 'Food'),
            ('video_project_list', 'AI-assisted Video Editing'),
            ('assistant_chat', 'AI Assistant'),
        ):
            self.assertContains(
                response, f'href="{reverse(route)}" class="button" aria-label="Open {name}">Open</a>',
            )
        self.assertContains(response, 'Coming Soon', count=2)

    def test_food_add_and_edit_have_a_single_page_heading(self):
        add = food_item_create(self.request('/food/new/'))
        self.assertContains(add, '<h1 class="food-item-heading">Add food item</h1>')
        self.assertContains(add, 'name="csrfmiddlewaretoken"')
        self.assertContains(add, 'name="nutrition_basis_unit"')
        self.assertEqual(add.content.decode().count('<h1 '), 1)

        request = self.request('/food/1/edit/')
        html = render_to_string(
            'food/food_item_form.html',
            {'form': FoodItemForm(instance=FoodItem(pk=1)), 'is_edit': True},
            request=request,
        )
        self.assertIn('<h1 class="food-item-heading">Edit food item</h1>', html)
        self.assertEqual(html.count('<h1 '), 1)

    def test_video_project_form_keeps_native_review_choice(self):
        response = project_create(self.request('/video/new/'))
        self.assertContains(response, '<label for="id_project_review_mode">Review mode</label>')
        self.assertContains(response, '<select name="review_mode"')
        self.assertContains(response, '<option value="both" selected>Manual approval and automatic selection</option>')
        self.assertContains(response, 'name="csrfmiddlewaretoken"')


class HomePageTests(OwnerTestCase):
    def test_home_page_returns_200(self):
        response = self.client.get('/')
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, reverse('food_today'))

    def test_food_page_returns_200(self):
        response = self.client.get('/food/')
        self.assertEqual(response.status_code, 200)

    def test_navigation_current_path_and_single_skip_target(self):
        cases = [
            ('/?date=2026-01-01', '/', 'page'),
            ('/food/today/?date=2026-01-01', reverse('food_today'), 'page'),
            ('/food/', reverse('food_today'), 'location'),
            ('/food/catalogue/', reverse('food_today'), 'location'),
            ('/video/', reverse('video_project_list'), 'page'),
            ('/video/new/', reverse('video_project_list'), 'location'),
            ('/assistant/', reverse('assistant_chat'), 'page'),
        ]
        for path, href, current in cases:
            with self.subTest(path=path):
                response = self.client.get(path)
                self.assertEqual(response.status_code, 200)
                parser = ShellParser()
                parser.feed(response.content.decode())
                self.assertEqual(parser.nav_count, 1)
                self.assertEqual(parser.disclosures, 1)
                self.assertEqual([link['href'] for link in parser.links], [
                    '/', reverse('food_today'), reverse('video_project_list'), reverse('assistant_chat'),
                ])
                self.assertEqual([(link['href'], link['aria-current']) for link in parser.links
                                  if 'aria-current' in link], [(href, current)])
                self.assertEqual(len(parser.mains), 1)
                self.assertEqual(parser.mains[0].get('id'), 'main-content')
                self.assertEqual(parser.mains[0].get('tabindex'), '-1')
                self.assertEqual(len(parser.skips), 1)
                self.assertEqual(parser.skips[0].get('href'), '#main-content')

    def test_diagnostics_link_requires_active_superuser(self):
        user_model = get_user_model()
        users = [
            (AnonymousUser(), False),
            (user_model(username='regular', is_active=True), False),
            (user_model(username='staff', is_active=True, is_staff=True), False),
            (user_model(username='inactive', is_active=False, is_superuser=True), False),
            (user_model(username='admin', is_active=True, is_superuser=True), True),
        ]
        for user, visible in users:
            with self.subTest(user=str(user)):
                request = RequestFactory().get('/')
                request.user = user
                html = render_to_string('base.html', request=request)
                parser = ShellParser()
                parser.feed(html)
                self.assertEqual(reverse('diagnostics_system') in [link['href'] for link in parser.links], visible)

    @skipUnless(JS_RUNTIME, 'No installed JavaScript runtime')
    def test_navigation_resize_keeps_focused_controls_available(self):
        request = RequestFactory().get('/')
        request.user = AnonymousUser()
        html = render_to_string('base.html', request=request)
        script = html.split('<script>', 1)[1].split('</script>', 1)[0]
        harness = r"""
const navLink = {focus() { document.activeElement = this; }};
const summary = {};
const media = {matches: false, addEventListener(name, callback) { this.change = callback; }};
const disclosure = {
  open: true,
  contains(element) { return element === navLink || element === summary; },
  querySelector(selector) { return selector === 'summary' ? summary : navLink; }
};
const document = {activeElement: null, getElementById() { return disclosure; }};
const window = {matchMedia() { return media; }};
"""
        assertions = r"""
if (!disclosure.open) throw Error('desktop navigation closed');
document.activeElement = navLink; media.matches = true; media.change();
if (!disclosure.open) throw Error('focused link hidden on resize');
document.activeElement = summary; media.matches = false; media.change();
if (!disclosure.open || document.activeElement !== navLink) throw Error('desktop focus lost');
document.activeElement = null; media.matches = true; media.change();
if (disclosure.open) throw Error('narrow navigation did not collapse');
"""
        result = subprocess.run(
            [JS_RUNTIME, '-e', harness + script + assertions],
            text=True, capture_output=True, timeout=10,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
