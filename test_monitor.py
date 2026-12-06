import monitor as m
import shutil
import unittest
from subprocess import CompletedProcess
from unittest.mock import patch
from monitor import (
    OFFICIAL, PREVIEW, TextHTML, document_candidate, federal_register, feed_read, finding,
    is_official_url, normalize, official_page, public_inspection, read_document, relevant, scan_documents,
    select_documents, deadline_mentions, extract_pdf, google_news_checks,
)


def make_pdf(text):
    content = b'BT /F1 12 Tf 72 720 Td (' + text + b') Tj ET'
    objects = [
        b'<< /Type /Catalog /Pages 2 0 R >>',
        b'<< /Type /Pages /Kids [3 0 R] /Count 1 >>',
        b'<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R '
        b'/Resources << /Font << /F1 5 0 R >> >> >>',
        f'<< /Length {len(content)} >>\n'.encode() + b'stream\n' + content + b'\nendstream',
        b'<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>',
    ]
    pdf = b'%PDF-1.4\n'
    offsets = []
    for index, item in enumerate(objects, start=1):
        offsets.append(len(pdf))
        pdf += f'{index} 0 obj\n'.encode() + item + b'\nendobj\n'
    xref = len(pdf)
    trailer = f'xref\n0 {len(objects) + 1}\n0000000000 65535 f \n'
    trailer += ''.join(f'{offset:010d} 00000 n \n' for offset in offsets)
    trailer += f'trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n'
    return pdf + trailer.encode()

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

    def test_generic_official_page_and_attachment(self):
        agency = 'https://www.uscis.gov'
        country = agency + '/humanitarian/temporary-protected-status/TPS-Ukraine'
        notice = agency + '/newsroom/alerts/calendar-update'
        source = b'<main><p>Temporary Protected Status (TPS) for Ukraine. This page records official updates.</p><a href="/newsroom/alerts/calendar-update">Read more</a><a href="https://uscis.gov.example.net/private.pdf">Read more PDF</a></main>'
        content = b'<main><p>The attached instructions describe Form I-9 for Ukrainian TPS EAD A12/C19 beneficiaries and their employers.</p><a href="/sites/default/files/notice.pdf">Download</a></main>'
        with patch('monitor.request', side_effect=[(source, 'HTTP 200', country), (content, 'HTTP 200', notice)]):
            index = official_page('USCIS', 'TPS Ukraine', (country,))
            self.assertEqual([item['url'] for item in index.documents], [notice])
            probe, document = read_document(index.documents[0])
        self.assertTrue(document['relevant'])
        self.assertIn('Form I-9', document['signals'])
        self.assertEqual([item['url'] for item in probe.documents], [agency + '/sites/default/files/notice.pdf'])
        self.assertFalse(is_official_url('https://uscis.gov.example.net/private.pdf'))

    @unittest.skipUnless(shutil.which('pdftotext'), 'PDF extraction requires pdftotext')
    def test_date_appears_only_inside_preliminary_pdf(self):
        url = 'https://public-inspection.federalregister.gov/2026-99999.pdf'
        candidate = document_candidate(finding('General notice', url, '', 'Public Inspection', PREVIEW), 1)
        pdf = make_pdf(b'Ukraine TPS EAD A12 and Form I-9 reminder. Term ends April 19th, 2027.')
        with patch('monitor.request', return_value=(pdf, 'HTTP 200', url)):
            probe, document = read_document(candidate)
        self.assertTrue(probe.attempts[0]['ok'])
        self.assertEqual(document['category'], PREVIEW)
        self.assertEqual(document['kind'], 'PDF')
        self.assertIn('19 апреля 2027', document['signals'])

    def test_unchanged_document_is_suppressed_but_revision_is_reported(self):
        url = 'https://www.uscis.gov/newsroom/general-notice'
        candidate = document_candidate(finding('Employer update', url, '', 'USCIS', OFFICIAL), 3)
        checks = [type('Index', (), {'documents': [candidate]})()]
        timestamp = '2026-12-06T08:40:00-08:00'
        initial = b'<main><p>USCIS issued a notice to employers about Ukraine TPS and employment authorization. Read the latest Form I-9 instructions.</p></main>'
        changed = initial.replace(b'latest', b'updated')
        with patch('monitor.request', side_effect=[
            (initial, 'HTTP 200', url), (initial, 'HTTP 200', url), (changed, 'HTTP 200', url),
        ]):
            _, first, _, _, versions = scan_documents(checks, set(), {}, timestamp)
            _, second, _, _, versions = scan_documents(checks, set(), versions, timestamp)
            _, third, _, _, _ = scan_documents(checks, set(), versions, timestamp)
        self.assertEqual(first[0]['status'], 'прочитан впервые')
        self.assertEqual(second, [])
        self.assertEqual(third[0]['status'], 'изменился текст')

    def test_access_page_is_replaced_by_official_text(self):
        original = 'https://www.federalregister.gov/documents/example'
        raw_text = 'https://www.federalregister.gov/documents/full_text/text/example.txt'
        candidate = document_candidate(
            finding('Employment Authorization Documents', original, '', 'Federal Register', OFFICIAL),
            0, alternates=(raw_text,),
        )
        blocked = b'<main><p>Federal Register access page. Please request access to read the material and try again.</p></main>'
        document_text = b'Ukraine Temporary Protected Status and employment authorization documents for A12 and C19.'
        with patch('monitor.request', side_effect=[
            (blocked, 'HTTP 200', 'https://unblock.federalregister.gov/'),
            (document_text, 'HTTP 200', raw_text),
        ]):
            probe, document = read_document(candidate)
        self.assertFalse(probe.attempts[0]['ok'])
        self.assertTrue(probe.attempts[1]['ok'])
        self.assertEqual(document['url'], raw_text)
        self.assertEqual(document['kind'], 'текст')

    def test_pdf_version_query_does_not_duplicate_the_document(self):
        pdf = 'https://public-inspection.federalregister.gov/2026-54321.pdf'
        candidates = [document_candidate(finding('Notice', url, '', 'Public Inspection', PREVIEW), 0)
                      for url in (pdf, pdf + '?1234567890')]
        selected, deferred = select_documents(candidates, {}, 10, set())
        self.assertEqual(len(selected), 1)
        self.assertEqual(deferred, 0)

    def test_ocr_runs_only_on_pages_with_sparse_text_and_keeps_page_order(self):
        native = b'Native text about United States employment eligibility and the applicable EAD rules.'
        recognized = 'Ukraine TPS EAD A12 valid through January 31, 2028 in a test document.'
        with (
            patch('monitor.subprocess.run', return_value=CompletedProcess([], 0, stdout=native + b'\f\f')),
            patch('monitor.recognize_pdf_page', return_value=recognized) as ocr,
        ):
            text, details = extract_pdf(b'%PDF-1.4')
        ocr.assert_called_once_with(b'%PDF-1.4', 2)
        self.assertTrue(text.endswith(recognized))
        self.assertEqual(details['recognized'], [2])
        self.assertEqual(deadline_mentions(text)[0][0], 'January 31, 2028')

    def test_google_rate_limit_records_skipped_queries_without_requesting_them(self):
        queries = [('Веб-поиск', term) for term in ('first', 'second', 'third')]
        with patch('monitor.request', return_value=(None, 'HTTP 429', '')) as request:
            checks = google_news_checks(queries)
        self.assertEqual(request.call_count, 1)
        self.assertEqual([check.coverage for check in checks], ['недоступен', 'пропущен', 'пропущен'])
        self.assertEqual(checks[1].attempts, [])

    def test_deadline_extraction_accepts_a_different_date_with_context(self):
        text = 'EADs issued under this designation remain valid through 01/31/2028.'
        self.assertEqual(deadline_mentions(text)[0][0], '01/31/2028')
        self.assertEqual(deadline_mentions('A meeting about Form I-9 took place on January 31, 2028.'), [])

    def test_employer_guidance_without_country(self):
        self.assertTrue(m.employer_rule('Form I-9 Supplement B Reverification and Rehires'))
        self.assertTrue(m.employer_rule('Automatic EAD extensions for A12 and C19'))
        self.assertFalse(m.employer_rule('New cafeteria menu for all employers'))
        self.assertFalse(m.employer_rule('EAD ' + 'unrelated ' * 40 + 'extension'))
        xml = b'<rss><channel><item><title>Reverification on Form I-9</title><link>https://example.org/x</link></item></channel></rss>'
        self.assertEqual(len(feed_read(xml, 'test')), 1)

    def test_sitemap_discovers_new_pages_and_ignores_external_links(self):
        url = m.USCIS + '/sitemap.xml'
        index = f'<sitemapindex><sitemap><loc>{url}?page=1</loc></sitemap></sitemapindex>'.encode()
        data = b'<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9"><url><loc>https://www.uscis.gov/new/ukraine-tps</loc></url><url><loc>https://www.uscis.gov/new/i-9-reverification</loc><lastmod>2026-12-01</lastmod></url><url><loc>https://fake.example/ukraine-tps</loc></url></urlset>'
        with patch('monitor.request', side_effect=[(index, 'OK', url), (m.gzip.compress(data), 'OK', url)]):
            check = m.sitemap('USCIS', url, 0)
        self.assertEqual(len(check.documents), 2)
        self.assertEqual(check.documents[1]['modified'], '2026-12-01')
        self.assertFalse(check.documents[1]['published'])
        self.assertFalse(check.records)

    def test_sitemap_access_page_is_an_error(self):
        url = m.USCIS + '/sitemap.xml'
        with patch('monitor.request', return_value=(b'<html>Denied</html>', 'OK', url)):
            self.assertEqual(m.sitemap('USCIS', url, 0).coverage, 'недоступен')

    def test_fr_number_resolves_to_published_xml(self):
        url = m.FR + '/public-inspection/2026-12345/example'
        xml = m.FR + '/documents/full_text/xml/2026/12/01/2026-12345.xml'
        info = m.json.dumps(dict(document_number='2026-12345', publication_date='2026-12-01',
                                 full_text_xml_url=xml, title='Published Ukraine TPS notice')).encode()
        body = b'<NOTICE><P>Notice concerning Temporary Protected Status for Ukraine and employment authorization for TPS beneficiaries.</P></NOTICE>'
        candidate = document_candidate(finding('Notice', url, '', 'source', PREVIEW), 2)
        with patch('monitor.request', side_effect=[(None, 'HTTP 403', url), (info, 'OK', m.FR),
                                                   (body, 'OK', xml)]):
            probe, doc = read_document(candidate)
        self.assertEqual(doc['category'], OFFICIAL)
        self.assertEqual(doc['kind'], 'XML')
        self.assertEqual(doc['published'], '2026-12-01')
        self.assertEqual(probe.coverage, 'частично')

    def test_mismatched_fr_number_rejected(self):
        url = m.FR + '/documents/2026-12345'
        item = document_candidate(finding('Notice', url, '', 'source'), 2)
        with patch('monitor.request', side_effect=[(None, 'HTTP 403', url),
                (b'{"document_number":"2026-99999"}', 'OK', m.FR)]):
            probe, doc = read_document(item)
        self.assertIsNone(doc)
        self.assertEqual(probe.coverage, 'недоступен')

    def test_switching_copies_then_editing_dates(self):
        a = dict(url='html', relevant=True, sha256='1', signals={'EAD': ['old date']})
        b = dict(a, url='pdf', sha256='2')
        state, _ = m.record_version({}, a, 't')
        state, event = m.record_version(state, b, 't')
        self.assertEqual(event['status'], 'впервые прочитана другая копия')
        state, event = m.record_version(state, a, 't')
        self.assertIsNone(event)
        state, event = m.record_version(state, dict(a, sha256='3', signals={'EAD': ['new date']}), 't')
        self.assertEqual(event['status'], 'изменился текст')
        self.assertEqual(event['edits'], [dict(topic='EAD', old='old date', new='new date')])

    def test_disappearing_link_retried_and_removed_after_success(self):
        url = m.USCIS + '/notice'
        item = document_candidate(finding('Ukraine TPS', url, '', 'source'), 1)
        queue = {}
        content = b'<main>Ukraine TPS employment authorization guidance for A12 and C19 is discussed in this test document.</main>'
        with patch('monitor.request', side_effect=[(None, 'HTTP 503', url), (content, 'OK', url)]):
            scan_documents([m.Probe('g','n',documents=[item])], set(), {}, '2026-12-01', queue)
            self.assertIn(url, queue)
            restored = m.json.loads(m.json.dumps(queue))
            _, events, _, _, _ = scan_documents([], set(), {}, '2026-12-02', restored)
        self.assertEqual(events[0]['url'], url)
        self.assertFalse(restored)
        with patch('monitor.request') as get:
            scan_documents([], set(), {}, '2026-12-10', queue)
            get.assert_not_called()
        self.assertFalse(queue)

    def test_new_general_rule_flagged_for_review(self):
        url = m.USCIS + '/new/form-i-9-reverification'
        item = document_candidate(finding('Form I-9 reverification', url, '', 'source'), 3)
        body = b'<main>Form I-9 reverification and rehire instructions for employers. Please review the instructions below.</main>'
        with patch('monitor.request', return_value=(body, 'OK', url)):
            _, doc = read_document(item)
        self.assertTrue(doc['relevant'])
        self.assertFalse(doc['ukraine_context'])

    def test_backup_runs_only_when_needed(self):
        now = m.datetime.fromisoformat('2026-12-06T12:45:00-08:00')
        state = dict(last_run='2026-12-06T12:34:00-08:00', last_core_ok=True)
        self.assertFalse(m.scan_due(now, state))
        self.assertTrue(m.scan_due(now, dict(state, last_core_ok=False)))
        self.assertTrue(m.scan_due(now, dict(state, last_run='2026-12-06T12:32:00-08:00')))
        self.assertTrue(m.scan_due(now, {}))
        self.assertTrue(m.scan_due(now + m.timedelta(hours=6), state))

    def test_schedule_handles_both_clock_changes_and_midnight(self):
        for now, last in [('2027-03-14T06:45:00-07:00', '2027-03-14T13:34:00+00:00'),
                          ('2027-11-07T06:45:00-08:00', '2027-11-07T14:34:00+00:00'),
                          ('2027-01-01T00:10:00-08:00', '2026-12-31T18:40:00-08:00')]:
            self.assertFalse(m.scan_due(m.datetime.fromisoformat(now), dict(last_run=last, last_core_ok=True)))

    def test_nonimmigration_incidental_abstract_is_ignored(self):
        entry = dict(title='Commercial Driver License', abstract='Ukraine temporary protected status',
                     agencies=[dict(name='Transportation Department')], document_number='2026-11111')
        with patch('monitor.request', return_value=(m.json.dumps(dict(results=[entry])).encode(), 'OK', m.FR)):
            self.assertEqual(federal_register('Ukraine', '2026-01-01').records, [])

    def test_court_pdf_is_queued_for_reading(self):
        url = m.GPO + '/app/details/USCOURTS-mad-1_26-cv-13038/context'
        pdf = m.GPO + '/content/pkg/USCOURTS-mad-1_26-cv-13038/pdf/USCOURTS-mad-1_26-cv-13038-1.pdf'
        page = ('<main>' + 'Court docket entries ' * 7 + f'<a href="{pdf}">PDF</a></main>').encode()
        with patch('monitor.request', return_value=(page, 'OK', url)):
            check = official_page('Федеральные суды', 'Court', (url,))
        self.assertIn(pdf, [item['url'] for item in check.documents])

    def test_two_links_to_one_text_count_once_even_across_runs(self):
        links = [m.USCIS + '/old', m.USCIS + '/new']
        items = [document_candidate(finding('Ukraine TPS', url, '', 'source'), 1) for url in links]
        final = m.USCIS + '/canonical'
        data = b'<main>Ukraine TPS employment authorization guidance for A12 and C19 is discussed in this test document.</main>'
        check = m.Probe('g', 'n', documents=items)
        with patch('monitor.request', return_value=(data, 'OK', final)):
            probes, events, formats, _, versions = scan_documents([check], set(), {}, '2026-12-01')
            self.assertEqual((len(probes), len(events), formats), (2, 1, {'HTML': 1}))
            del versions[links[1]]
            _, events, _, _, _ = scan_documents([check], set(), versions, '2026-12-02')
            self.assertEqual(events, [])

if __name__ == '__main__':
    unittest.main()
