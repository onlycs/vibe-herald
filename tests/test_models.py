"""Catalog discovery never runs inference; model taps preserve topic context."""
from contextlib import contextmanager
import importlib.machinery
import importlib.util
import pathlib
import sys
import threading
import time
import unittest
from unittest.mock import patch

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'lib'))
from herald import think

ROWS = [{'engine':'claude','model':'opus','name':'Opus','efforts':['low','medium','high','max']},
        {'engine':'claude','model':'haiku','name':'Haiku','efforts':[]},
        {'engine':'codex','model':'gpt-probe','name':'GPT Probe',
         'efforts':['low','high','max','ultra'],'default_effort':'low'}]

class CatalogTests(unittest.TestCase):
    def test_catalog_keeps_model_specific_effort_capabilities(self):
        @contextmanager
        def process(cmd):
            def ask(messages, matches):
                return {'type':'control_response','response':{'subtype':'success',
                        'request_id':'herald-models','response':{'models':[
                        {'value':'opus','displayName':'Opus','supportsEffort':True,
                         'supportedEffortLevels':['low','medium','high','max']},
                        {'value':'haiku','displayName':'Haiku'}]}}}
            yield ask
        with patch.object(think,'_catalog_process',process):
            self.assertEqual(think.available_models('claude'),ROWS[:2])

    def test_claude_uses_only_an_initialize_request(self):
        captured=[]
        @contextmanager
        def process(cmd):
            self.assertIn('--no-session-persistence',cmd)
            def ask(messages,matches):
                captured.extend(messages)
                result={'type':'control_response','response':{'subtype':'success','request_id':'herald-models',
                        'response':{'models':[{'value':'haiku','displayName':'Haiku'}, {'value':'haiku'}]}}}
                self.assertTrue(matches(result))
                return result
            yield ask
        with patch.object(think,'_catalog_process',process):
            self.assertEqual(think.available_models('claude'),[ROWS[1]])
        self.assertEqual(len(captured),1)
        self.assertEqual(captured[0]['request']['subtype'],'initialize')
        self.assertNotIn('prompt',captured[0])

    def test_codex_includes_hidden_models_and_every_page(self):
        captured=[]
        @contextmanager
        def process(cmd):
            self.assertEqual(cmd,['codex','app-server'])
            def ask(messages,matches):
                captured.extend(messages)
                request=messages[-1]
                value={'id':request['id'],'result':({} if request['method']=='initialize' else
                     {'data':[{'model':'one','displayName':'One'}], 'nextCursor':'page2'} if request['id']==2 else
                     {'data':[{'model':'two','displayName':'Two',
                               'supportedReasoningEfforts':[{'reasoningEffort':'max'},{'reasoningEffort':'ultra'}],
                               'defaultReasoningEffort':'max'}], 'nextCursor':None})}
                self.assertTrue(matches(value)); return value
            yield ask
        with patch.object(think,'_catalog_process',process):
            rows=think.available_models('codex')
            self.assertEqual([r['model'] for r in rows],['one','two'])
            self.assertEqual(rows[1]['efforts'],['max','ultra'])
            self.assertEqual(rows[1]['default_effort'],'max')
        listing=[r for r in captured if r.get('method')=='model/list']
        self.assertTrue(all(r['params']['includeHidden'] for r in listing))
        self.assertEqual(listing[1]['params']['cursor'],'page2')
        self.assertNotIn('turn/start',[r.get('method') for r in captured])



if __name__=='__main__':unittest.main()
