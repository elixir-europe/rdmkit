import sys
import argparse
import os
import re
import time
from ruamel.yaml import YAML
import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
import frontmatter
from urllib.parse import urlparse

class NullRepresenter:
    def __init__(self):
        self.count = 0

    def __call__(self, repr, data):
         ret_val = repr.represent_scalar(u'tag:yaml.org,2002:null', u'')
         self.count += 1
         return ret_val
         

def process_args():
    '''parse command-line arguments
    '''

    parser = argparse.ArgumentParser(prog='Tools Validator',
                                     description='This script will convert the tool and resources table to a yaml file while injecting bio.tools and FAIRsharing IDs where needed.',)
    parser.add_argument('--reg',
                        default=False,
                        action="store_true",
                        help='Enable TeSS, bio.tools and FAIRsharing lookup. The FAIRsharing lookup needs a GraphQL API key in the FAIRSHARING_GRAPHQL_KEY environment variable')

    args = parser.parse_args()

    return args


def parse_acronym(query):
    m = re.match(r"(.*)\s\((.*)\)", query)
    if m:
        return {"fullname": m.group(1), "acronym": m.group(2)}


def client(url):
    """API object fetcher"""
    session = requests.Session()
    retry = Retry(connect=3, backoff_factor=15)
    adapter = HTTPAdapter(max_retries=retry)
    session.mount('http://', adapter)
    session.mount('https://', adapter)
    r = session.get(url)
    if r.status_code == requests.codes.ok:
        return r.json()


def tess_available(query):
    acronym = parse_acronym(query)
    def fetch_output(query):
        return client(
            f'https://tess.elixir-europe.org/materials.json_api?q="{query}"&page_number=1&page_size=30')
    if len(fetch_output(query)['data']) > 0:
        return query
    if acronym and len(fetch_output(acronym['fullname'])['data']) > 0:
        return acronym['fullname']


def biotools_available(query):
    acronym = parse_acronym(query)
    if acronym and client(f"https://bio.tools/api/tool/{acronym['acronym'].lower()}/?format=json"):
        return acronym['acronym'].lower()
    elif client(f"https://bio.tools/api/tool/{query.lower()}/?format=json"):
        return query.lower()
    elif len(query) > 4:
        json_output = client(
            f"https://bio.tools/api/t/?format=json&q='{query}'")
        if json_output['count'] != 0:
            for tool in json_output['list']:
                if tool['name'].lower() == query.strip().lower():
                    return tool['biotoolsID']
        else:
            json_output = client(
                f"https://bio.tools/api/t/?format=json&q='{query}'")
            if json_output['count'] != 0:
                for tool in json_output['list']:
                    if query.strip().lower() in tool['name'].lower():
                        return tool['biotoolsID']


def fairsharing_graphql(query, variables, key):
    """POST a query to the FAIRsharing GraphQL API, waiting and retrying when rate limited."""
    headers = {
        'Accept': 'application/json',
        'Content-Type': 'application/json',
        'X-GraphQL-Key': key,
    }
    for attempt in range(1, FAIRSHARING_MAX_ATTEMPTS + 1):
        response = requests.post(FAIRSHARING_GRAPHQL_URL, headers=headers, json={
                                 'query': query, 'variables': variables}, timeout=60)
        if response.status_code not in (429, 502, 503, 504):
            break
        if attempt == FAIRSHARING_MAX_ATTEMPTS:
            raise RuntimeError(f"still getting {response.status_code} after {attempt} attempts")
        retry_after = response.headers.get('Retry-After', '')
        wait = int(retry_after) if retry_after.isdigit() else 15 * 2 ** attempt
        print(f"FAIRsharing answered {response.status_code}, retrying in {wait}s")
        time.sleep(wait)
    if not response.ok:
        # FAIRsharing answers 501 when the key is missing or not valid
        raise RuntimeError(f"FAIRsharing answered {response.status_code}, check the FAIRSHARING_GRAPHQL_KEY")
    output = response.json()
    if output.get('errors'):
        raise RuntimeError(output['errors'])
    return output['data']


def fairsharing_match(query, records):
    """Pick the FAIRsharing ID of the first search result that matches the tool name.

    A record matches when its name contains the tool name, with or without the
    "(ACRONYM)" part. Unless the names are identical, the acronym also has to be
    the abbreviation of the record, so that "Darwin Core (DwC)" is not matched
    to "Darwin Core Germplasm" (DwC-germplasm).
    """
    acronym = parse_acronym(query)
    names = [query.lower()]
    if acronym:
        names.append(acronym['fullname'].lower())
    for record in records:
        if not record['doi']:
            continue
        name = record['name'].lower()
        abbreviation = (record['abbreviation'] or '').strip().lower()
        if name not in names:
            if not any(n in name for n in names):
                continue
            if acronym and abbreviation and abbreviation != acronym['acronym'].lower():
                continue
        return record['doi'].split(".")[-1]


def fairsharing_lookup(names, key):
    """Search FAIRsharing for every tool name and return {tool name: FAIRsharing ID} for the matches.

    The searches are sent in batches, one aliased query per name, so that a whole
    batch costs a single HTTP request and we stay below the FAIRsharing rate limit.
    """
    found = {}
    for start in range(0, len(names), FAIRSHARING_BATCH_SIZE):
        batch = names[start:start + FAIRSHARING_BATCH_SIZE]
        declarations = ", ".join(f"$q{i}: String" for i in range(len(batch)))
        searches = "\n".join(
            f'  r{i}: advancedSearchFast(q: $q{i}, where: {{operator: "_and", fields: []}}) {{ name abbreviation doi }}'
            for i in range(len(batch)))
        query = f"query ({declarations}) {{\n{searches}\n}}"
        variables = {f"q{i}": name for i, name in enumerate(batch)}
        try:
            output = fairsharing_graphql(query, variables, key)
        except Exception as e:
            sys.exit(f"FAIRsharing lookup failed after {start} of {len(names)} tools: {e}")
        for i, name in enumerate(batch):
            match = fairsharing_match(name, output[f"r{i}"])
            if match:
                found[name] = match
        time.sleep(FAIRSHARING_DELAY)
    return found


def remove_prefix(s, prefix):
    return s[s[:len(prefix)].index(prefix) + len(prefix):]

# --------- Variables ---------

yaml_path = "_data/tool_and_resource_list.yml"
rootdir = 'pages/'
allowed_registries = ['biotools', 'fairsharing', 'tess']
FAIRSHARING_GRAPHQL_URL = "https://api.fairsharing.org/graphql"
FAIRSHARING_BATCH_SIZE = 20   # searches per HTTP request
FAIRSHARING_DELAY = 2         # seconds between HTTP requests
FAIRSHARING_MAX_ATTEMPTS = 5  # per HTTP request, waiting 30s, 60s, 120s and 240s in between
my_represent_none = NullRepresenter()

args = process_args()
main_list = []

if args.reg:
    fairsharing_key = os.environ.get('FAIRSHARING_GRAPHQL_KEY')
    if not fairsharing_key:
        sys.exit("The FAIRSHARING_GRAPHQL_KEY environment variable is needed for the FAIRsharing lookup.")
with open(yaml_path, 'r') as read_obj:
    yaml=YAML(typ='safe')
    yaml.default_flow_style = False
    yaml.representer.add_representer(type(None), my_represent_none)
    yaml.width = 1000
    all_tools = yaml.load(read_obj)

    # FAIRsharing lookup, upfront for all tools that have no FAIRsharing ID yet
    fairsharing_ids = {}
    if args.reg:
        fairsharing_ids = fairsharing_lookup(
            [tool['name'] for tool in all_tools
             if tool.get('url') and len(tool['name']) > 4 and not (tool.get('registry') or {}).get('fairsharing')],
            fairsharing_key)

    # Looping over tools
    for i, tool in enumerate(all_tools):
        if 'id' not in tool.keys() or tool['id'] != re.sub('[^0-9a-zA-Z]+', ' ', re.sub(r"[\(\[].*?[\)\]]", "", tool['id'])).strip().replace(" ", "-").lower():
            sys.exit(f"{tool['name']} has an no or incorrect ID. Make sure the ID is kebab-case and only contains alphanumerical characters.")
        tool_name = tool['name']
        # Only include keys if there are values:
        if 'related_pages' in tool and tool['related_pages']:
            print( f'ERROR: The tool "{tool_name}" contains `related_pages` as metadata field, which is not supported.\n')
            sys.exit()
        if 'registry' in tool and tool['registry']:
            for registry, identifier in tool['registry'].items():
                if registry == 'fairsharing' and identifier and not re.fullmatch(r'[a-zA-Z0-9]+', str(identifier)):
                    sys.exit(
                        f'{tool_name}: use only the code after FAIRsharing. in the DOI, '
                        'not the full DOI or URL.'
                    )
                if registry not in allowed_registries:
                    print(
                        f'ERROR: The table contains the registry "{registry}" in row which is not allowed.\n' + f"Allowed registries are {', '.join(allowed_registries)}.\n")
                    sys.exit(
                        f'The table contains the registry "{registry}" in row which is not allowed.\n' + f"Allowed registries are {', '.join(allowed_registries)}.\n")
        if 'url' in tool and tool['url']:
            validation = urlparse(tool['url'])
            if not validation.scheme and not validation.netloc:
                print( f'ERROR: The tool "{tool_name}" contains has an invalid url: {tool["url"]}\n')
                sys.exit()


# --------- Pulling from FAIRsharing, TeSS and Bio.tools ---------
            if args.reg:
                registry = {}
                if 'registry' in tool:
                    registry = tool['registry']
                # TeSS Lookup
                check_tess = tess_available(tool_name)
                if check_tess:
                    registry['tess'] = check_tess
                else: 
                    if 'tess' in registry.keys():
                        del registry['tess']
                # Bio.tools Lookup
                if 'biotools' not in registry.keys() or not registry['biotools'] :
                    check_biotools = biotools_available(tool_name)
                    if check_biotools:
                        registry['biotools'] = check_biotools
                if 'biotools' in registry.keys() and not registry['biotools']:
                    del registry['biotools']

                # FAIRsharing Lookup
                if 'fairsharing' not in registry.keys() or not registry['fairsharing']:
                    if tool_name in fairsharing_ids:
                        registry['fairsharing'] = fairsharing_ids[tool_name]
                if 'fairsharing' in registry.keys() and not registry['fairsharing']:
                    del registry['fairsharing']

                # Add populated registry dict to the main list
                if registry:
                    tool['registry'] = registry
                # Delete empty dict
                if 'registry' in tool and not tool['registry']:
                    del tool['registry']
        main_list.append(tool)
        print(f"{i}. {tool['name']} is parsed.")

with open(yaml_path, 'w') as yaml_file:
    yaml.dump(main_list, yaml_file)

print("----> YAML is dumped successfully")
