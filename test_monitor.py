import unittest
from unittest.mock import patch
from monitor import normalize, relevant, feed_read, public_inspection, official_page, federal_register, TextHTML

class Tests(unittest.TestCase):
    def test_topic(self):
        self.assertTrue(relevant('Ukraine TPS extension'))
        self.assertTrue(relevant('Ukrainian employment authorization'))
        self.assertFalse(relevant('Honduras TPS extension'))
        self.assertFalse(relevant('Ukraine election'))
    def test_normalization(self):
        self.assertEqual(normalize('https://EXAMPLE.com/a/#b'),'https://example.com/a')
        self.assertEqual(normalize('file:///etc/passwd'),'')
    def test_rss(self):
        xml=b'<rss><channel><item><title>Ukraine TPS EAD update</title><link>https://example.com/p</link><description>USCIS Form I-9</description><pubDate>today</pubDate></item></channel></rss>'
        self.assertEqual(feed_read(xml,'fixture')[0]['url'],'https://example.com/p')
    def test_atom(self):
        xml=b'<feed xmlns="http://www.w3.org/2005/Atom"><entry><title>Ukraine TPS</title><link href="https://example.org/x"/><summary>EAD guidance</summary></entry></feed>'
        self.assertEqual(len(feed_read(xml,'fixture')),1)
    def test_html_text(self):
        p=TextHTML();p.feed('<p>USCIS</p><script>ignore me</script><p>Ukraine TPS</p>')
        self.assertNotIn('ignore me',' '.join(p.data_parts))

    def test_public_inspection_rejects_unrecognized_schema(self):
        with patch('monitor.request', side_effect=[
            (b'{"unexpected": []}', 'HTTP 200', ''),
            (None, 'HTTP 403', ''), (None, 'HTTP 503', ''),
        ]):
            report = public_inspection()
        self.assertEqual(report.coverage, 'недоступен')
        self.assertIn('неизвестная схема', report.attempts[0]['status'])

    def test_official_fallback_preserves_primary_error(self):
        first = 'https://www.uscis.gov/tps'
        second = 'https://content.govdelivery.com/accounts/USDHSCIS/bulletins/1'
        page = b'<main><p>Ukraine TPS alert had a recent revision concerning EAD A12 and C19 and an explanation for Form I-9.</p></main>'
        with patch('monitor.request', side_effect=[
            (None, 'HTTP 403', first), (page, 'HTTP 200', second),
        ]):
            result = official_page('USCIS', 'TPS Ukraine', (first, second))
        self.assertEqual(result.coverage, 'частично')
        self.assertIn(second, result.pages)
        self.assertEqual(result.attempts[0]['status'], 'HTTP 403')


    def test_fr_rejects_incidental_country_mention_in_abstract(self):
        data = b'{"results":[{"title":"Commercial Driver License","abstract":"Ukraine employment authorization","document_number":"2026-12345"},{"title":"Removal of Automatic Extensions for Certain Employment Authorization Documents","html_url":"https://www.federalregister.gov/d/2026-12346","document_number":"2026-12346"}]}'
        with patch('monitor.request', return_value=(data, 'HTTP 200', '')):
            report = federal_register('Ukraine employment authorization', '2026-09-01')
        self.assertEqual([item['id'] for item in report.records], ['fr:2026-12346'])

if __name__ == '__main__':
    unittest.main()
