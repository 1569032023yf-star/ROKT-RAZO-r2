"""Evidence-based, bounded city selection for the local Inventory queue."""
from collections import Counter
import csv
from datetime import datetime, timezone
import io
import json
import shutil
import subprocess
import tempfile
from urllib.error import URLError
from pathlib import Path
from threading import Lock
from concurrent.futures import ThreadPoolExecutor
from urllib.request import urlopen

from inventory_tasks import places
from discovery.providers.seattle_licenses import records

CENSUS_BASE = 'https://www2.census.gov/programs-surveys/acs/summary_file/2024/table-based-SF/data/5YRData/'
TABLES = ('b01003', 'b19013', 'b11005')


def nonnegative(value):
    try:
        number=int(value)
        return number if number >= 0 else None
    except (TypeError, ValueError):
        return None


def parse_census(stream):
    result={}
    for row in csv.DictReader(stream,delimiter='|'):
        geo=row['GEO_ID']
        if geo.startswith('1600000US53') and len(geo)==16:
            result[geo[9:]]={k:nonnegative(v) for k,v in row.items() if k!='GEO_ID'}
    if not result:
        raise ValueError('人口统计来源未返回华盛顿州城市记录')
    return result


def census_table(table):
    url=CENSUS_BASE+'acsdt5y2024-'+table+'.dat'
    try:
        with urlopen(url,timeout=12) as response:
            return parse_census(io.TextIOWrapper(response,encoding='utf-8-sig'))
    except (URLError,OSError,TimeoutError):
        executable=shutil.which('curl')
        if executable is None:
            raise
        with tempfile.TemporaryFile() as downloaded:
            try:
                subprocess.run([executable,'--silent','--show-error','--fail','--retry','2',
                                '--connect-timeout','12','--max-time','90',url],
                               stdout=downloaded,stderr=subprocess.PIPE,check=True,timeout=300)
            except (subprocess.CalledProcessError,subprocess.TimeoutExpired) as error:
                raise OSError('人口汇总文件下载失败，请稍后重试') from error
            downloaded.seek(0)
            return parse_census(io.TextIOWrapper(downloaded,encoding='utf-8-sig'))


class CityRecommendations:
    def __init__(self, directory, tasks, maps=None):
        self.directory=Path(directory)
        self.tasks=tasks
        self.maps=maps
        self.guard=Lock()

    def prepare(self, required=('b01003',), include_licenses=True):
        self.directory.mkdir(parents=True,exist_ok=True)
        def table_cached(table):
            path=self.directory / (table+'.json')
            if path.exists():
                return json.loads(path.read_text())
            if table not in required:
                return {}
            result=census_table(table)
            self._save(path,result)
            return result
        with ThreadPoolExecutor(3) as pool:
            tables=dict(zip(TABLES,pool.map(table_cached,TABLES)))
        census={'observed_at':datetime.fromtimestamp((self.directory/'b01003.json').stat().st_mtime,timezone.utc).isoformat(),'tables':tables}
        if not include_licenses:
            return census,{'counts':{},'observed_at':None}
        license_file=self.directory/'license_counts.json'
        fresh=license_file.exists() and datetime.now(timezone.utc).timestamp()-license_file.stat().st_mtime<86400
        if not fresh:
            counts=records({'$select':'upper(city) AS city,count(*) AS n',
                           '$where':"upper(state)='WA' AND naics_code IN ('459120','459420','459210')",
                           '$group':'upper(city)','$limit':2000})
            if not counts or len(counts)>=2000:
                raise ValueError('来源城市统计不完整')
            self._save(license_file,{'observed_at':datetime.now(timezone.utc).isoformat(),
                                    'counts':{r['city']:int(r['n']) for r in counts}})
        return census,json.loads(license_file.read_text())

    @staticmethod
    def _save(path,value):
        temporary=path.with_suffix('.tmp')
        temporary.write_text(json.dumps(value,ensure_ascii=False))
        temporary.replace(path)

    def recommend(self, body):
        if set(body) not in ({'mode','minimum','maximum','limit','require_records'}, {'mode','minimum','maximum','limit','require_records','source'}):
            raise ValueError('筛选字段无效')
        source=body.get('source','seattle_active_licenses')
        if source not in ('seattle_active_licenses','browser_maps'):raise ValueError('采集来源无效')
        maps_mode=source=='browser_maps'
        if maps_mode and (body['mode']=='records' or body['require_records']):
            raise ValueError('地图选城不使用营业执照数量筛选，请选择人口、家庭或探索策略')
        mode=body['mode']
        if not isinstance(mode,str) or mode not in ('small','records','family','explore'):
            raise ValueError('该策略尚缺少可核实的数据')
        low,high,limit=body['minimum'],body['maximum'],body['limit']
        if type(low) is not int or low<0:
            raise ValueError('人口估计下限必须为非负整数')
        if type(high) is not int or high<0:
            raise ValueError('人口估计上限必须为非负整数')
        if high<low:
            raise ValueError('人口估计上限不能小于下限')
        if type(limit) is not int or limit<1:
            raise ValueError('候选城市数量必须为大于 0 的整数')
        if type(body['require_records']) is not bool:
            raise ValueError('来源记录筛选选项无效')
        with self.guard:
            census,licenses=self.prepare(('b01003','b11005') if mode=='family' else ('b01003',),include_licenses=not maps_mode)
        source_tasks=self.maps if maps_mode else self.tasks
        queued={r['place'] for r in source_tasks.snapshot(summary_only=True)['runs']} if source_tasks else set()
        candidates=[]
        excluded={'already_queued':0,'missing_population':0,'population_range':0,'no_records':0,'uncertain_family':0,'ambiguous_name':0}
        state_places=[p for p in places.load() if p['state']=='WA']
        name_counts=Counter(places.key(p['name']) for p in state_places)
        for p in state_places:
            if p['id'] in queued:
                excluded['already_queued']+=1
                continue
            if name_counts[places.key(p['name'])]!=1:
                excluded['ambiguous_name']+=1
                continue
            poprow=census['tables']['b01003'].get(p['id'],{})
            pop=poprow.get('B01003_E001')
            if pop is None:
                excluded['missing_population']+=1
                continue
            if not low<=pop<=high:
                excluded['population_range']+=1
                continue
            count=licenses['counts'].get(p['name'].upper(),0)
            if body['require_records'] and not count:
                excluded['no_records']+=1
                continue
            family=census['tables']['b11005'].get(p['id'],{})
            total,children=family.get('B11005_E001'),family.get('B11005_E002')
            share=children/total if total and children is not None and children<=total else None
            incomerow=census['tables']['b19013'].get(p['id'],{})
            income=incomerow.get('B19013_E001')
            uncertain=bool(not total or children is None or not children or
                family.get('B11005_M001') is None or family.get('B11005_M002') is None or
                (family.get('B11005_M001') or 0)/total>.3 or (family.get('B11005_M002') or 0)/children>.3)
            if mode=='family' and (share is None or uncertain):
                excluded['uncertain_family']+=1
                continue
            reasons={'small':'人口估计较少，按人口从小到大排列',
                     'records':'当前执照来源可查记录较多',
                     'family':'含未成年人住户占比较高，误差通过筛选',
                     'explore':'在符合筛选条件的城市中随机探索'}
            candidates.append({**p,'population':pop,'population_moe':poprow.get('B01003_M001'),
                               'income':income,'income_moe':incomerow.get('B19013_M001'),'family_share':share,'family_uncertain':uncertain,
                               'source_records':None if maps_mode else count,'reason':reasons[mode]})
        if mode=='small':
            candidates.sort(key=lambda p:(p['population'],-(p['source_records'] or 0),p['id']))
        elif mode=='records':
            candidates.sort(key=lambda p:(-p['source_records'],p['population'],p['id']))
        elif mode=='family':
            candidates.sort(key=lambda p:(-p['family_share'],p['population'],p['id']))
        else:
            from random import SystemRandom
            SystemRandom().shuffle(candidates)
        return {'items':candidates[:limit],'eligible':len(candidates),'excluded':excluded,'mode':mode,
                'population_source':'ACS 2020–2024 五年估计','population_url':CENSUS_BASE,
                'population_observed_at':census['observed_at'],'records_observed_at':licenses['observed_at'],
                'source':source,
                'coverage':('地图按城市检索玩具店、书店与礼品店；商家数量需实际检索后确认，不受执照覆盖限制。' if maps_mode else '西雅图市有效营业执照，按登记城市和三个零售行业筛选。记录数仅代表本来源覆盖。'),
                'rule':{'small':'人口从小到大；同人口时来源记录较多者优先',
                        'records':'按本来源可查执照数从多到少',
                        'family':'按含未成年人住户占比从高到低；住户数及含未成年人住户数相对误差均不超过30%',
                        'explore':'符合条件后随机排序，每次生成可能不同'}[mode]}
