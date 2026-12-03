import unittest

from merchant_workspace import classify


class VerifiedContactProjectionTests(unittest.TestCase):
    def setUp(self):
        self.row = {'id':1,'version':0,'business_name':'Sample Books','city':'Sultan',
                    'formatted_address':'123 Main St','phone':'555-1234','website':'','email':''}
        self.result = {'matched_business_name':'Sample Books','matched_city':'Sultan',
                       'source_address':'123 Main St','source_phone':'555-1234',
                       'website':'https://sample.invalid/','email':'info@sample.invalid',
                       'confidence':'matched_public_business','evidence':[
                           {'field':'website','value':'https://sample.invalid/',
                            'url':'https://www.sample.invalid/','content_sha256':'a'*64},
                           {'field':'email','value':'info@sample.invalid',
                            'url':'https://www.sample.invalid/contact','content_sha256':'b'*64}]}

    def row_with(self, state='complete', result=None, **overrides):
        return classify({**self.row,**overrides,
                         'enrichment':{'state':state,'result':self.result if result is None else result}})

    def test_verified_complete_contact_is_already_saved_and_leaves_manual_list(self):
        row = self.row_with()
        self.assertEqual(row['email'],'info@sample.invalid')
        self.assertEqual(row['website'],'https://sample.invalid/')
        self.assertTrue(row['public_email_saved'])
        self.assertFalse(row['manual'])

    def test_manual_override_and_record_conflicts_are_not_replaced(self):
        self.assertEqual(self.row_with(version=1,email='manual@example.invalid')['email'],'manual@example.invalid')
        self.assertEqual(self.row_with(version=1)['email'],'')
        self.assertEqual(self.row_with(validation_status='location_review')['email'],'')
        self.assertEqual(self.row_with(city='Omak')['email'],'')
        self.assertEqual(self.row_with(website='https://different.invalid/')['email'],'')

    def test_retained_or_unproven_email_does_not_count_as_saved(self):
        self.assertEqual(self.row_with(state='network_error')['email'],'')
        self.assertEqual(self.row_with(result={**self.result,'retained_verified_result':True})['email'],'')
        self.assertEqual(self.row_with(result={**self.result,'evidence':self.result['evidence'][:1]})['email'],'')
        self.assertEqual(self.row_with(state='no_public_email')['email'],'')
