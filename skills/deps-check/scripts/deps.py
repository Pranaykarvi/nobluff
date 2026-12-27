#!/usr/bin/env python3
"""Compare what the code imports with what the project declares. Never installs or runs anything.

Reads Python and JavaScript/TypeScript. Uses the network only with --online or --vet.
Exit 0: nothing wrong found. 1: problem found, or a registry warning. 2: could not check."""
import argparse
import ast
import configparser
import json
import os
import re
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
import warnings
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath

try:
    import tomllib
except ImportError:
    tomllib = None

# ---------------------------------------------------------------- name tables

STDLIB = set("""__future__ __main__ _thread abc aifc antigravity argparse array ast asynchat asyncio asyncore atexit audioop
base64 bdb binascii binhex bisect builtins bz2 cProfile calendar cgi cgitb chunk cmath cmd code codecs codeop collections
colorsys compileall compression concurrent configparser contextlib contextvars copy copyreg crypt csv ctypes curses
dataclasses datetime dbm decimal difflib dis distutils doctest email encodings ensurepip enum errno faulthandler fcntl
filecmp fileinput fnmatch formatter fractions ftplib functools gc genericpath getopt getpass gettext glob graphlib grp gzip
hashlib heapq hmac html http idlelib imaplib imghdr imp importlib inspect io ipaddress itertools json keyword lib2to3
linecache locale logging lzma mailbox mailcap marshal math mimetypes mmap modulefinder msilib msvcrt multiprocessing netrc
nis nntplib nt ntpath nturl2path numbers opcode operator optparse os ossaudiodev parser pathlib pdb pickle pickletools pipes
pkgutil platform plistlib poplib posix posixpath pprint profile pstats pty pwd py_compile pyclbr pydoc pydoc_data pyexpat
queue quopri random re readline reprlib resource rlcompleter runpy sched secrets select selectors shelve shlex shutil signal
site smtpd smtplib sndhdr socket socketserver spwd sqlite3 sre_compile sre_constants sre_parse ssl stat statistics string
stringprep struct subprocess sunau symbol symtable sys sysconfig syslog tabnanny tarfile telnetlib tempfile termios test
textwrap this threading time timeit tkinter token tokenize tomllib trace traceback tracemalloc tty turtle turtledemo types
typing unicodedata unittest urllib uu uuid venv warnings wave weakref webbrowser winreg winsound wsgiref xdrlib xml xmlrpc
zipapp zipfile zipimport zlib zoneinfo""".split()) | set(getattr(sys, "stdlib_module_names", ()))

# import name -> packages that provide it. The first is the one to suggest.
PROVIDERS = {k: v.split("|") for k, v in (line.split("=") for line in """
PIL=pillow|pillow-simd
cv2=opencv-python|opencv-python-headless|opencv-contrib-python|opencv-contrib-python-headless
yaml=pyyaml
_yaml=pyyaml
sklearn=scikit-learn|scikit-learn-intelex
skimage=scikit-image
bs4=beautifulsoup4
dateutil=python-dateutil
dotenv=python-dotenv
jwt=pyjwt
jose=python-jose|jose
Crypto=pycryptodome|pycrypto
Cryptodome=pycryptodomex
OpenSSL=pyopenssl
git=gitpython
gitdb=gitdb
github=pygithub
gitlab=python-gitlab
serial=pyserial
usb=pyusb
magic=python-magic|python-magic-bin|file-magic
docx=python-docx
pptx=python-pptx
fitz=pymupdf
pymupdf=pymupdf
attr=attrs
attrs=attrs
nacl=pynacl
zmq=pyzmq
MySQLdb=mysqlclient
mysql=mysql-connector-python|mysql-connector
psycopg2=psycopg2|psycopg2-binary
psycopg=psycopg|psycopg-binary
ldap=python-ldap
ldap3=ldap3
memcache=python-memcached
pylibmc=pylibmc
slugify=python-slugify|unicode-slugify
markdown=markdown
markdown_it=markdown-it-py
jinja2=jinja2
werkzeug=werkzeug
flask_cors=flask-cors
rest_framework=djangorestframework
rest_framework_simplejwt=djangorestframework-simplejwt
corsheaders=django-cors-headers
django_filters=django-filter
environ=django-environ|environ-config
debug_toolbar=django-debug-toolbar
crispy_forms=django-crispy-forms
allauth=django-allauth
storages=django-storages
oauth2_provider=django-oauth-toolkit
import_export=django-import-export
celery=celery
kombu=kombu
telegram=python-telegram-bot
telebot=pytelegrambotapi
discord=discord-py|py-cord|discord
slack=slackclient
slack_sdk=slack-sdk
socketio=python-socketio
engineio=python-engineio
multipart=python-multipart|multipart
python_multipart=python-multipart
socks=pysocks
dns=dnspython
whois=python-whois
nmap=python-nmap
scapy=scapy
win32api=pywin32
win32con=pywin32
win32gui=pywin32
win32com=pywin32
pythoncom=pywin32
pywintypes=pywin32
wx=wxpython
gi=pygobject
OpenGL=pyopengl
Xlib=python-xlib
pynput=pynput
xdg=pyxdg|xdg
levenshtein=levenshtein
Levenshtein=levenshtein|python-levenshtein
fuzzywuzzy=fuzzywuzzy
Bio=biopython
rdkit=rdkit|rdkit-pypi
igraph=igraph|python-igraph
community=python-louvain
umap=umap-learn
hdbscan=hdbscan
imblearn=imbalanced-learn
mlxtend=mlxtend
xgboost=xgboost|xgboost-cpu
tensorflow=tensorflow|tensorflow-cpu|tensorflow-gpu|tensorflow-macos|tf-nightly|intel-tensorflow
tensorflow_hub=tensorflow-hub
tflite_runtime=tflite-runtime
torch=torch
faiss=faiss-cpu|faiss-gpu
onnxruntime=onnxruntime|onnxruntime-gpu
sentence_transformers=sentence-transformers
pytorch_lightning=pytorch-lightning
speech_recognition=speechrecognition
whisper=openai-whisper
gtts=gtts
pyaudio=pyaudio
sounddevice=sounddevice
soundfile=soundfile
skopt=scikit-optimize
skvideo=scikit-video
surprise=scikit-surprise
stable_baselines3=stable-baselines3
gym=gym
Box2D=box2d|box2d-py
pywt=pywavelets
mpl_toolkits=matplotlib
pylab=matplotlib
talib=ta-lib
fake_useragent=fake-useragent
googleapiclient=google-api-python-client
google_auth_oauthlib=google-auth-oauthlib
apiclient=google-api-python-client
oauth2client=oauth2client
googlemaps=googlemaps
firebase_admin=firebase-admin
botocore=botocore|boto3
kafka=kafka-python|kafka-python-ng
confluent_kafka=confluent-kafka
consul=python-consul
etcd3=etcd3
elasticsearch_dsl=elasticsearch-dsl
pymongo=pymongo
bson=pymongo
gridfs=pymongo
redis=redis
rediscluster=redis-py-cluster
influxdb_client=influxdb-client
clickhouse_driver=clickhouse-driver
cassandra=cassandra-driver|scylla-driver
neo4j=neo4j
snowflake=snowflake-connector-python|snowflake-snowpark-python
databricks=databricks-sdk|databricks-sql-connector
pinecone=pinecone|pinecone-client
qdrant_client=qdrant-client
weaviate=weaviate-client
chromadb=chromadb|chromadb-client
airflow=apache-airflow|apache-airflow-core
beam=apache-beam
apache_beam=apache-beam
flink=apache-flink
pkg_resources=setuptools
setuptools=setuptools
_distutils_hack=setuptools
_pytest=pytest
py=py|pytest
pluggy=pluggy
factory=factory-boy
freezegun=freezegun
responses=responses
pytest_asyncio=pytest-asyncio
pytest_mock=pytest-mock
grpc=grpcio
grpc_tools=grpcio-tools
grpc_status=grpcio-status
grpc_health=grpcio-health-checking
grpc_reflection=grpcio-reflection
lz4=lz4
zstd=zstd
zstandard=zstandard
snappy=python-snappy|cramjam
Cython=cython
pyximport=cython
cairo=pycairo
cairosvg=cairosvg
barcode=python-barcode
qrcode=qrcode
pyzbar=pyzbar
pypdf=pypdf
PyPDF2=pypdf2
pdfminer=pdfminer-six|pdfminer
reportlab=reportlab
weasyprint=weasyprint
xlsxwriter=xlsxwriter
unidecode=unidecode
nltk=nltk
MeCab=mecab-python3
opencc=opencc|opencc-python-reimplemented
readability=readability-lxml
newspaper=newspaper3k|newspaper4k
feedparser=feedparser
tweepy=tweepy
praw=praw
youtube_dl=youtube-dl
yt_dlp=yt-dlp
ffmpeg=ffmpeg-python
moviepy=moviepy
mutagen=mutagen
vlc=python-vlc
gnupg=python-gnupg
pam=python-pam
decouple=python-decouple
pythonjsonlogger=python-json-logger
json_log_formatter=json-log-formatter
rapidjson=python-rapidjson
simplejson=simplejson
jsonpath_ng=jsonpath-ng
crontab=python-crontab|crontab
croniter=croniter
daemon=python-daemon
systemd=systemd-python
sh=sh
editor=python-editor
prompt_toolkit=prompt-toolkit
pygments=pygments
docutils=docutils
sphinx_rtd_theme=sphinx-rtd-theme
stdnum=python-stdnum
phonenumbers=phonenumbers|phonenumberslite
stripe=stripe
paypalrestsdk=paypalrestsdk
openid=python3-openid
saml2=pysaml2
onelogin=python3-saml
jks=pyjks
ntplib=ntplib
netaddr=netaddr
ibm_db=ibm-db
cx_Oracle=cx-oracle
pyodbc=pyodbc
pymssql=pymssql
hvac=hvac
keystoneclient=python-keystoneclient
novaclient=python-novaclient
RPi=rpi-gpio|rpi-lgpio
smbus=smbus|smbus-cffi
bluetooth=pybluez
can=python-can
cantools=cantools
osgeo=gdal
shapefile=pyshp
mpi4py=mpi4py
jaxlib=jaxlib|jax
cupy=cupy|cupy-cuda11x|cupy-cuda12x
pynvml=nvidia-ml-py|pynvml
agents=openai-agents
mcp=mcp
llama_cpp=llama-cpp-python
ruamel=ruamel-yaml
socketserver_reuseport=socketserver-reuseport
IPython=ipython
jupyter_client=jupyter-client
nbformat=nbformat
ipywidgets=ipywidgets
async_timeout=async-timeout
typing_extensions=typing-extensions
importlib_metadata=importlib-metadata
importlib_resources=importlib-resources
exceptiongroup=exceptiongroup
tomli=tomli
toml=toml
lazy_object_proxy=lazy-object-proxy
graphql=graphql-core
jsonschema=jsonschema
pyasn1_modules=pyasn1-modules
wand=wand
zxcvbn=zxcvbn|zxcvbn-python
bcrypt=bcrypt
user_agents=user-agents
nats=nats-py
pika=pika
paho=paho-mqtt
pyrogram=pyrogram|kurigram
pysnmp=pysnmp|pysnmp-lextudio
absl=absl-py
flatbuffers=flatbuffers
hydra=hydra-core
omegaconf=omegaconf
lightning=lightning
peft=peft
PyQt5=pyqt5
PyQt6=pyqt6
PyQt5_sip=pyqt5-sip
PySide6=pyside6|pyside6-essentials
sip=sip
binaryornot=binaryornot
pyscreeze=pyscreeze
seleniumwire=selenium-wire
webdriver_manager=webdriver-manager
playwright=playwright|pytest-playwright
undetected_chromedriver=undetected-chromedriver
""".strip().splitlines())}

KNOWN_PY = {n for names in PROVIDERS.values() for n in names}
PYTHON2 = set("cStringIO StringIO cPickle urllib2 urlparse httplib ConfigParser Queue Tkinter tkMessageBox __builtin__ commands HTMLParser cookielib Cookie SocketServer BaseHTTPServer SimpleHTTPServer xmlrpclib sets thread".split())
GOOGLE = {"protobuf": "protobuf", "auth": "google-auth", "oauth2": "google-auth", "genai": "google-genai",
          "generativeai": "google-generativeai", "api_core": "google-api-core", "api": "googleapis-common-protos",
          "rpc": "googleapis-common-protos", "type": "googleapis-common-protos", "colab": "google-colab", "adk": "google-adk",
          "cloud.bigquery": "google-cloud-bigquery", "cloud.ndb": "google-cloud-ndb",
          "cloud.aiplatform": "google-cloud-aiplatform", "resumable_media": "google-resumable-media"}
NAMESPACES = {"google", "azure", "opentelemetry", "zope", "jaraco", "backports", "sphinxcontrib", "llama_index", "ruamel",
              "airflow", "snowflake", "databricks", "mysql", "plone", "collective", "msgraph", "flufl", "paste", "repoze"}

# package -> packages it brings with it. Importing those works today but is not promised.
BRINGS = {k: v.split() for k, v in {
    "fastapi": "starlette pydantic typing-extensions anyio", "flask": "werkzeug jinja2 click itsdangerous markupsafe blinker",
    "django": "asgiref sqlparse", "requests": "urllib3 certifi idna charset-normalizer", "httpx": "httpcore anyio certifi h11",
    "pandas": "numpy python-dateutil pytz", "matplotlib": "numpy pillow cycler packaging", "scikit-learn": "numpy scipy joblib",
    "scipy": "numpy", "seaborn": "numpy pandas matplotlib", "torchvision": "torch numpy pillow", "tensorflow": "numpy keras",
    "transformers": "numpy tokenizers huggingface-hub safetensors", "boto3": "botocore s3transfer", "pytest": "pluggy packaging iniconfig",
    "sqlalchemy": "typing-extensions greenlet", "flask-sqlalchemy": "sqlalchemy flask", "sqlmodel": "sqlalchemy pydantic",
    "flask-migrate": "alembic flask-sqlalchemy", "alembic": "sqlalchemy mako", "pydantic": "pydantic-core typing-extensions",
    "pydantic-settings": "pydantic python-dotenv", "aiohttp": "multidict yarl", "celery": "kombu billiard vine", "sphinx": "docutils jinja2 pygments",
    "djangorestframework": "django", "beautifulsoup4": "soupsieve", "jinja2": "markupsafe", "typer": "click rich", "rich": "pygments",
    "openai": "httpx pydantic", "anthropic": "httpx pydantic", "langchain": "langchain-core pydantic", "langgraph": "langchain-core",
    "scikit-image": "numpy scipy pillow", "opencv-python": "numpy", "torch": "numpy", "xgboost": "numpy scipy", "discord-py": "aiohttp",
    "mkdocs": "markdown jinja2 click", "tox": "packaging", "cryptography": "cffi", "google-cloud-storage": "google-auth google-api-core",
}.items()}
JS_BRINGS = {"jest": {"@jest/globals", "expect"}, "next": {"server-only", "client-only", "styled-jsx"}, "@playwright/test": {"playwright", "playwright-core"},
             "react-router-dom": {"react-router"}, "redux-toolkit": {"redux"}, "@reduxjs/toolkit": {"redux", "immer", "reselect"},
             "express": {"body-parser"}, "vite": {"rollup", "esbuild"}, "gatsby": {"gatsby-link"}, "@nestjs/core": {"rxjs"},
             "@storybook/react": {"@storybook/types"}, "typeorm": {"reflect-metadata"}, "expo": {"@expo/vector-icons"}}

HOST_PY = set("bpy bmesh mathutils maya pymel hou unreal nuke sublime sublime_plugin idaapi idc idautils ida_hexrays machine micropython utime ujson "
              "network gdb lldb xbmc xbmcgui xbmcaddon xbmcplugin pcbnew FreeCAD arcpy js pyodide pyscript dbutils obspython gimpfu qgis".split())
HOST_JS = {"vscode", "system", "webpage", "phantom", "k6", "electron", "meteor", "bun", "aws-lambda"}

NODE = set("""assert async_hooks buffer child_process cluster console constants crypto dgram diagnostics_channel dns domain events fs
http http2 https inspector module net os path perf_hooks process punycode querystring readline repl sea stream string_decoder sys
test timers tls trace_events tty url util v8 vm wasi worker_threads zlib""".split())
NODE_NOT_NPM = {"fs", "crypto", "http", "https", "os", "child_process", "net", "tls", "zlib", "worker_threads"}

# Used from a command line, a config file or another package, so never "unused".
TOOLS_PY = re.compile(r"""^(?:pytest.*|flake8.*|pep8.*|pylint.*|mypy.*|types-.*|.*-stubs|stubs-.*|sphinx.*|mkdocs.*|mkdocstrings.*|pymdown-extensions|
black|blue|ruff|isort|autoflake|autopep8|yapf|pyright|basedpyright|bandit|safety|pip-audit|pip-tools|pip|uv|tox.*|nox.*|coverage.*|codecov|coveralls|build|twine|wheel|
setuptools.*|hatch.*|poetry.*|flit.*|pdm.*|maturin|pre-commit|prek|commitizen|bump2version|bumpversion|bump-my-version|towncrier|virtualenv|pyupgrade|vulture|
invoke|gunicorn|uvicorn.*|hypercorn|daphne|waitress|uwsgi|gevent|greenlet|eventlet|uvloop|httptools|watchfiles|watchdog|ipython|ipykernel|ipdb|pudb|jupyter.*|notebook|nbconvert|
nbstripout|psycopg2?(?:-binary|-c|-pool)?|asyncpg|aiosqlite|aiomysql|pymysql|mysqlclient|cx-oracle|oracledb|pyodbc|aioodbc|python-multipart|email-validator|itsdangerous|
whitenoise|tzdata|certifi|openpyxl|xlrd|xlsxwriter|odfpy|lxml|html5lib|pyarrow|fastparquet|tables|tabulate|brotli.*|pyopenssl|pysocks|h2|hiredis|django-.*|
opentelemetry-.*|tensorboard|accelerate|sentencepiece|protobuf|kaleido|cython|pybabel|babel|gdown|pygments|honcho|supervisor|locust|dvc.*|alembic|yamllint|
ansible.*|awscli|cffi|bcrypt|argon2-cffi|passlib|sqlfluff|dbt-.*|streamlit|graphviz|pyinstaller|nuitka|cx-freeze|apache-airflow-providers-.*|s3fs|gcsfs|fsspec|adlfs)$""".replace("\n", ""))
TOOLS_JS = re.compile(r"""^(?:@types/.*|(?:@[^/]+/)?(?:eslint|prettier|babel|jest|vitest|webpack|rollup|vite|postcss|stylelint|tailwindcss|commitlint|remark|rehype|karma|gulp|grunt|esbuild|
parcel|metro|storybook|nx|turbo|semantic-release|tsconfig|swc|cspell|cypress|playwright|ts-)(?:[-/].*)?|@(?:babel|eslint|typescript-eslint|commitlint|semantic-release|storybook|swc|rollup|parcel|nx|
tailwindcss|vitejs|vitest|testing-library|tsconfig|changesets|release-it|expo|capacitor|sveltejs|astrojs|nuxt|angular|biomejs|fontsource|fontsource-variable|electron-forge)/.*|.*-(?:loader|cli|webpack-plugin|plugin|preset|polyfill|scripts)|
@.*/(?:cli|.*-plugin|.*-config|config|tsconfig)|typescript|tslib|tsx|nodemon|pm2|concurrently|cross-env|rimraf|husky|lint-staged|np|npm-run-all.*|serve|http-server|autoprefixer|cssnano|sass|sass-embedded|node-sass|less|stylus|
react|react-dom|react-native.*|react-is|next|nuxt|gatsby.*|expo.*|vue|svelte|astro|preact|zone\.js|core-js|regenerator-runtime|whatwg-fetch|sharp|bufferutil|utf-8-validate|pg|pg-native|pg-hstore|mysql2?|sqlite3|better-sqlite3|tedious|oracledb|
pino-pretty|prisma|@prisma/client|drizzle-kit|typedoc.*|jsdoc|nyc|c8|mocha|chai|tap|ava|jsdom|happy-dom|patch-package|husky|open|dotenv|graphql|reflect-metadata|knip|depcheck|wrangler|vercel|netlify)$""".replace("\n", ""))

POPULAR_PY = set("""requests numpy pandas scipy matplotlib scikit-learn tensorflow torch torchvision transformers keras flask django fastapi
starlette uvicorn gunicorn pydantic sqlalchemy alembic celery redis pymongo psycopg2 psycopg2-binary boto3 botocore urllib3 certifi
idna charset-normalizer six python-dateutil pytz pyyaml jinja2 markupsafe click rich typer colorama tqdm pillow opencv-python beautifulsoup4
lxml selenium scrapy aiohttp httpx websockets cryptography pyjwt bcrypt passlib paramiko pytest pytest-cov coverage mock hypothesis
black flake8 mypy pylint isort ruff tox setuptools wheel virtualenv poetry pip packaging attrs typing-extensions python-dotenv
openai anthropic langchain langgraph tiktoken tokenizers huggingface-hub datasets accelerate sentence-transformers faiss-cpu chromadb
pinecone qdrant-client google-cloud-storage google-auth google-api-python-client protobuf grpcio azure-core azure-identity stripe twilio
sendgrid sentry-sdk prometheus-client structlog loguru orjson ujson simplejson marshmallow jsonschema cerberus networkx sympy
statsmodels seaborn plotly bokeh dash streamlit gradio jupyter notebook ipython ipykernel nltk spacy gensim xgboost lightgbm catboost
opencv-contrib-python scikit-image imageio pygame pyserial pyzmq psutil docker kubernetes ansible fabric invoke gitpython pygithub
tweepy discord-py python-telegram-bot pymysql mysqlclient asyncpg peewee tortoise-orm elasticsearch pyspark pyarrow dask polars
numba cython joblib cffi pycparser pycryptodome pynacl pyopenssl oauthlib requests-oauthlib requests-toolbelt cachetools tenacity
backoff arrow pendulum humanize tabulate termcolor prompt-toolkit pygments markdown docutils sphinx mkdocs werkzeug itsdangerous
flask-cors flask-sqlalchemy flask-login djangorestframework django-cors-headers openpyxl xlsxwriter python-docx pypdf reportlab
email-validator python-multipart uvloop greenlet gevent eventlet watchdog filelock platformdirs zipp importlib-metadata s3transfer awscli
jmespath wrapt decorator toml tomli ruamel-yaml regex chardet html5lib feedparser geopy shapely geopandas folium factory-boy faker
freezegun responses moto playwright apache-airflow prefect mlflow wandb optuna ray instructor litellm ollama crewai mcp""".split())
POPULAR_JS = set("""react react-dom react-router react-router-dom next vue nuxt svelte angular express koa fastify hapi lodash underscore
ramda axios node-fetch cross-fetch got superagent request moment dayjs date-fns luxon chalk colors commander yargs minimist inquirer ora
debug winston pino morgan body-parser cookie-parser cors helmet dotenv cross-env rimraf mkdirp glob fs-extra chokidar nodemon
typescript ts-node tslib webpack webpack-cli rollup vite esbuild parcel babel-core babel-loader eslint prettier jest mocha chai sinon
vitest cypress playwright puppeteer jsdom cheerio uuid nanoid classnames clsx zod yup joi ajv validator formik react-hook-form redux
react-redux redux-thunk redux-saga zustand mobx recoil immer rxjs graphql apollo-server mongoose mongodb mysql mysql2 pg redis
ioredis sequelize typeorm prisma knex sqlite3 better-sqlite3 socket.io socket.io-client ws jsonwebtoken bcrypt bcryptjs passport
multer nodemailer stripe twilio aws-sdk firebase firebase-admin openai langchain tailwindcss postcss autoprefixer sass less
styled-components bootstrap jquery three chart.js echarts leaflet framer-motion lucide-react react-icons react-query swr
async bluebird semver ms qs through2 readable-stream safe-buffer inherits event-stream form-data mime mime-types iconv-lite
handlebars ejs pug mustache marked highlight.js markdown-it dompurify sanitize-html js-yaml xml2js csv-parse papaparse sharp jimp
pdfkit pdf-lib archiver adm-zip electron electron-builder husky lint-staged concurrently npm-run-all lerna turbo storybook
core-js regenerator-runtime react-native expo eventemitter3 lru-cache p-limit execa shelljs ethers web3 viem wagmi bignumber.js
decimal.js mathjs d3 lit preact solid-js htmx.org alpinejs swiper gsap i18next react-i18next express-session express-validator""".split())

DEVISH = re.compile(r"(?:^|[^a-z])(?:dev\w*|tests?|testing|lint\w*|docs?|documentation|typ(?:e|es|ing)|mypy|ci|bench\w*|style|format|checks?|quality|debug|local|tools?|tooling|pre-commit|cov\w*|examples?|release)(?:[^a-z]|$)", re.I)
TEST_PATH = re.compile(r"(?:^|/)(?:tests?|testing|__tests__|__mocks__|specs?|e2e|cypress|playwright|[\w.]+[-_]tests?)/|(?:^|/)(?:test_[^/]*|[^/]*_tests?|conftest|testing|test_?utils?|pytest_plugin)\.py$"
                       r"|[.\-_](?:test|spec|e2e|cy|test-d)\.[cm]?[jt]sx?$|(?:^|/)(?:setup-?tests?|jest[.\-_]setup|vitest[.\-_]setup)\.[cm]?[jt]sx?$", re.I)
SIDE_PATH = re.compile(r"^(?:docs?|examples?|samples?|demos?|benchmarks?|bench|perf[\w-]*|build|scripts?|notebooks|\.[^/]+)/|(?:^|/)(?:setup|noxfile|fabfile|conf|dodo)\.py$|(?:^|/)stories/"
                       r"|\.config\.[cm]?[jt]sx?$|\.stories\.[cm]?[jt]sx?$|(?:^|/)(?:gulpfile|gruntfile|karma\.conf|webpack\.[^/]*|rollup\.[^/]*|\.[^/]+)\.[cm]?[jt]s$", re.I)
DENO = re.compile(r"deno(?:\.[\w-]+)?\.jsonc?$")
# Could be development helpers or part of the product.
UNCLEAR_PATH = re.compile(r"^(?:tools?|tasks|ci|hack)/|^tasks\.py$", re.I)
SKIP_DIR = {"node_modules", "bower_components", "vendor", "vendored", "_vendor", "third_party", ".git", "dist", ".venv", "venv", "site-packages", "__pycache__",
            ".tox", ".nox", ".next", ".nuxt", ".svelte-kit", ".nobluff", "fixtures", "__fixtures__", "testdata", "test-data", "__snapshots__", ".mypy_cache", ".pytest_cache",
            ".yarn", "bower", ".turbo", ".cache"}
JS_EXT = (".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx", ".mts", ".cts", ".vue", ".svelte", ".astro")
LOCKS = re.compile(r"(?:^|/)(?:package-lock\.json|npm-shrinkwrap\.json|yarn\.lock|pnpm-lock\.yaml|poetry\.lock|uv\.lock|pdm\.lock|Pipfile\.lock|bun\.lockb?|composer\.lock|Cargo\.lock)$")
CONFIG_TEXT = re.compile(r"(?:^|/)(?:[^/]*\.(?:ya?ml|toml|cfg|ini|json|jsonc|json5|sh|conf|env\.example|html|css|scss|less|mk|bat|ps1|service)|Dockerfile[^/]*|Procfile|Makefile|justfile|\.[a-z]+rc|\.npmrc|\.yarnrc)$", re.I)
REQ_FILE = re.compile(r"(?:^|/)(?:[\w.-]*requirements?[\w.-]*\.(?:txt|in|pip)|requirements/[^/]+\.(?:txt|in|pip))$", re.I)


class CannotCheck(Exception):
    pass


def norm(name):
    return re.sub(r"[-_.]+", "-", name).lower()


def squash(name):
    return re.sub(r"[-_.]+", "", name).lower()


# ---------------------------------------------------------------- small TOML reader for Python before 3.11

class Toml:
    """Enough TOML for dependency files."""

    def __init__(self, text):
        self.s, self.i = text.replace("\r\n", "\n"), 0

    def error(self, why):
        raise ValueError(f"line {self.s.count(chr(10), 0, self.i) + 1}: {why}")

    def peek(self):
        return self.s[self.i:self.i + 1]

    def space(self, lines=False):
        while self.i < len(self.s):
            c = self.s[self.i]
            if c in " \t" or (lines and c == "\n"):
                self.i += 1
            elif c == "#":
                end = self.s.find("\n", self.i)
                self.i = len(self.s) if end < 0 else end
            else:
                return

    def expect(self, c):
        if self.peek() != c:
            self.error(f"expected {c!r}")
        self.i += 1

    def string(self):
        q = self.peek()
        if self.s.startswith(q * 3, self.i):
            end = self.i + 3
            while True:
                end = self.s.find(q * 3, end)
                if end < 0:
                    self.error("unfinished string")
                if q == "'" or len(re.search(r"\\*$", self.s[self.i:end]).group()) % 2 == 0:
                    break
                end += 1
            raw = self.s[self.i + 3:end]
            self.i = end + 3
            while self.peek() == q:
                raw += q
                self.i += 1
            raw = raw[1:] if raw.startswith("\n") else raw
            raw = re.sub(r"\\\s*\n\s*", "", raw) if q == '"' else raw
        else:
            m = re.compile(r'"((?:[^"\\\n]|\\.)*)"' if q == '"' else r"'([^'\n]*)'").match(self.s, self.i)
            if not m:
                self.error("unfinished string")
            raw, self.i = m.group(1), m.end()
        if q == '"':
            esc = {"n": "\n", "t": "\t", "r": "\r", "b": "\b", "f": "\f", '"': '"', "\\": "\\", "e": "\x1b"}
            raw = re.sub(r"\\(u[0-9a-fA-F]{4}|U[0-9a-fA-F]{8}|.)", lambda m: chr(int(m[1][1:], 16)) if m[1][0] in "uU" else esc.get(m[1], m[0]), raw, flags=re.S)
        return raw

    def key(self):
        out = []
        while True:
            self.space()
            if self.peek() in ('"', "'"):
                out.append(self.string())
            else:
                m = re.compile(r"[A-Za-z0-9_-]+").match(self.s, self.i)
                if not m:
                    self.error("bad key")
                out.append(m.group())
                self.i = m.end()
            self.space()
            if self.peek() != ".":
                return out
            self.i += 1

    def value(self):
        c = self.peek()
        if c in ('"', "'") and c:
            return self.string()
        if c == "[":
            self.i += 1
            out = []
            while True:
                self.space(True)
                if self.peek() == "]":
                    self.i += 1
                    return out
                out.append(self.value())
                self.space(True)
                if self.peek() != "]":
                    self.expect(",")
        if c == "{":
            self.i += 1
            out = {}
            while True:
                self.space(True)
                if self.peek() == "}":
                    self.i += 1
                    return out
                self.pair(out)
                self.space(True)
                if self.peek() != "}":
                    self.expect(",")
        m = re.compile(r"[^,\]}\n#]+").match(self.s, self.i)
        if not m:
            self.error("missing value")
        self.i = m.end()
        word = m.group().strip()
        if word in ("true", "false"):
            return word == "true"
        try:
            return int(word.replace("_", ""), 0)
        except ValueError:
            if not re.match(r"[-+]?(?:inf|nan|\d[\w.:+-]*(?: \d\d:[\d.:+Z-]*)?)$", word):
                self.error(f"bad value {word!r}")
            return word

    def step(self, table, k):
        nxt = table.setdefault(k, {})
        nxt = nxt[-1] if isinstance(nxt, list) and nxt else nxt
        if not isinstance(nxt, dict):
            self.error(f"{k} is not a table")
        return nxt

    def pair(self, table):
        path = self.key()
        self.expect("=")
        self.space()
        for k in path[:-1]:
            table = self.step(table, k)
        table[path[-1]] = self.value()

    def parse(self):
        root = table = {}
        while True:
            self.space(True)
            if self.i >= len(self.s):
                return root
            if self.peek() == "[":
                many = self.s.startswith("[[", self.i)
                self.i += 2 if many else 1
                path = self.key()
                self.expect("]")
                if many:
                    self.expect("]")
                table = root
                for k in path[:-1]:
                    table = self.step(table, k)
                if many:
                    table.setdefault(path[-1], []).append({})
                table = self.step(table, path[-1])
            else:
                self.pair(table)
            self.space()
            if self.peek() not in ("\n", ""):
                self.error("unexpected text")


def load_toml(text):
    return tomllib.loads(text) if tomllib else Toml(text).parse()


def load_jsonc(text):
    """tsconfig files allow comments and trailing commas."""
    text = re.sub(r'("(?:[^"\\\n]|\\.)*")|//[^\n]*|/\*.*?\*/', lambda m: m[1] or " ", text, flags=re.S)
    text = re.sub(r'("(?:[^"\\\n]|\\.)*")|,(?=\s*[}\]])', lambda m: m[1] or "", text)
    return json.loads(text)


# ---------------------------------------------------------------- files

def git(root, *args, data=None):
    env = {k: v for k, v in os.environ.items() if k not in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY", "GIT_COMMON_DIR", "GIT_PREFIX", "GIT_NAMESPACE")}
    try:
        r = subprocess.run(["git", "-C", str(root), *args], input=data, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    except FileNotFoundError:
        return 127, b""
    return r.returncode, r.stdout


def wanted(path):
    p = PurePosixPath(path)
    if any(part in SKIP_DIR or part.endswith(".egg-info") for part in p.parts[:-1]) or "{{" in path:
        return False
    if LOCKS.search(path) or re.search(r"\.min\.[cm]?js$|\.bundle\.js$", path):
        return False
    return p.suffix in (".py", ".pyi", ".pyx") or p.suffix in JS_EXT or bool(REQ_FILE.search(path) or CONFIG_TEXT.search(path)) or p.name == "Pipfile" or bool(DENO.match(p.name))


def read_worktree(root):
    code, out = git(root, "ls-files", "-coz", "--exclude-standard")
    if code == 0:
        names = sorted(set(filter(None, os.fsdecode(out).split("\0"))))
    else:
        names = []
        for d, dirs, files in os.walk(root):
            dirs[:] = sorted(x for x in dirs if x not in SKIP_DIR and x != "build" and not (Path(d) / x / "pyvenv.cfg").exists())
            names += [(Path(d) / f).relative_to(root).as_posix() for f in files]
    files = {}
    for n in names:
        p = root / n
        if wanted(n) and p.is_file() and not p.is_symlink() and p.stat().st_size < 2_000_000:
            files[n] = p.read_bytes().decode("utf-8-sig", "replace")
    return files


def read_ref(root, ref):
    code, _ = git(root, "rev-parse", "--verify", "--quiet", "--end-of-options", ref + "^{commit}")
    if code == 127:
        raise CannotCheck("--since needs git")
    if code:
        raise CannotCheck(f"unknown git ref {ref!r}, or this is not a git repository")
    _, out = git(root, "ls-tree", "-rz", ref)
    todo = []
    for row in filter(None, os.fsdecode(out).split("\0")):
        meta, name = row.split("\t", 1)
        mode, kind, sha = meta.split()
        if kind == "blob" and mode != "120000" and wanted(name):
            todo.append((name, sha))
    code, blob = git(root, "cat-file", "--batch", data="".join(s + "\n" for _, s in todo).encode())
    if code:
        raise CannotCheck(f"git could not read {ref}")
    files, i = {}, 0
    for name, _ in todo:
        end = blob.index(b"\n", i)
        size = int(blob[i:end].split()[-1])
        if size < 2_000_000:
            files[name] = blob[end + 1:end + 1 + size].decode("utf-8-sig", "replace")
        i = end + size + 2
    return files


# ---------------------------------------------------------------- declared packages

class Dep:
    def __init__(self, lang, name, kind, src, scope, lookup=True, quiet=False, extras=(), real=None):
        self.lang, self.name, self.kind, self.src, self.scope = lang, name, kind, src, scope
        self.lookup, self.quiet, self.extras, self.real = lookup, quiet, set(extras), real or name
        self.key = norm(name) if lang == "py" else name


def parse_req(line):
    """(name, extras, has marker, comes from an index) or None."""
    line = line.strip()
    egg = re.search(r"[#&]egg=([\w.-]+)", line)
    if egg:
        return egg[1], [], False, False
    m = re.match(r"([A-Za-z0-9][\w.-]*)\s*(?:\[([^\]]*)\])?\s*(@|[<>=!~;,(]|$|\s)", line)
    if not m or "://" in line.split("@")[0]:
        wheel = re.search(r"/([\w.]+)-\d[^/]*\.whl", line)
        return (wheel[1], [], False, False) if wheel else None
    if re.match(r"[\w.-]+/", line) or line.endswith((".whl", ".tar.gz")):
        return None
    return m[1].rstrip("."), [norm(x.strip()) for x in (m[2] or "").split(",") if x.strip()], ";" in line, m[3] != "@"


def group_kind(name, strict=False):
    """strict: an extra called "tools" or "local" may well be a product feature."""
    if DEVISH.search(re.sub(r"local|tools?|release|format|style|checks?", "", name) if strict else name):
        return "dev"
    return "optional"


class Project:
    """Everything the manifests say, from a {path: text} dict."""

    def __init__(self, files, strict=True):
        self.files, self.strict = files, strict
        self.deps, self.manifests, self.scopes = [], [], {"py": set(), "js": set()}
        self.unsure = {}         # scope -> why its list may be incomplete
        self.names = {"py": set(), "js": set()}
        self.aliases = []        # (dir, prefix, is wildcard)
        self.bases = []          # tsconfig baseUrl folders
        self.private = {"py": False, "js": False}
        self.private_scopes = set()
        self.bundled = set()
        self.broken = []
        self.done = set()
        for path in sorted(files):
            name = PurePosixPath(path).name
            try:
                if name == "pyproject.toml":
                    self.pyproject(path)
                elif name == "Pipfile":
                    self.pipfile(path)
                elif name == "setup.cfg":
                    self.setup_cfg(path)
                elif name == "setup.py":
                    self.setup_py(path)
                elif name == "tox.ini":
                    self.tox(path)
                elif REQ_FILE.search(path):
                    self.requirements(path)
                elif re.match(r"environment[\w.-]*\.ya?ml$", name):
                    self.conda(path)
                elif name == "package.json":
                    self.package_json(path)
                elif re.match(r"(?:ts|js)config[\w.-]*\.json$", name):
                    self.tsconfig(path)
                elif DENO.match(name):
                    for k in (load_jsonc(files[path]).get("imports") or {}):
                        self.aliases.append((self.dir(path), k.rstrip("/"), True))
                elif name in (".npmrc", ".yarnrc", ".yarnrc.yml"):
                    self.npmrc(files[path])
                elif name == "pip.conf" and "index-url" in files[path]:
                    self.private["py"] = True
            except (ValueError, TypeError, AttributeError, configparser.Error) as e:
                self.broken.append((path, " ".join(str(e).split())[:120]))
        bad = [f"{p}: {e}" for p, e in self.broken if not TEST_PATH.search(p) and not SIDE_PATH.search(p) and "config" not in p]
        if bad and strict:
            raise CannotCheck("cannot read " + "; ".join(bad))

    @staticmethod
    def dir(path):
        d = PurePosixPath(path).parent.as_posix()
        return "" if d == "." else d

    def scope(self, lang, path):
        d = self.dir(path)
        if d.split("/")[-1] == "requirements":
            d = "/".join(d.split("/")[:-1])
        self.scopes[lang].add(d)
        if path not in self.manifests:
            self.manifests.append(path)
        return d

    def add_req(self, line, kind, path, scope, quiet=False):
        r = parse_req(line) if isinstance(line, str) else None
        if r:
            name, extras, marker, index = r
            self.deps.append(Dep("py", name, kind, path, scope, index, quiet or marker or "not directly required" in line, extras))

    def requirements(self, path, kind=None):
        if path in self.done or path not in self.files:
            return
        self.done.add(path)
        name = PurePosixPath(path).name
        if "constraint" in name:
            return
        scope = self.scope("py", path)
        text = re.sub(r"\\\n", " ", self.files[path])
        stem = re.sub(r"requirements?|\.(?:txt|in|pip)$|[-_.]", " ", name).strip()
        if not kind:
            kind = group_kind(stem) if stem else "prod"
            if kind != "dev" and re.search(r"prod|base|main|common|core|runtime|lock|all", stem):
                kind = "prod"
            if scope and (SIDE_PATH.search(path) or TEST_PATH.search(path)):
                kind = "dev"
        pinned = "# via" in text or "--hash=" in text or (name.endswith(".txt") and path[:-4] + ".in" in self.files)
        for line in text.splitlines():
            line = line.strip()
            inc = re.match(r"(?:-r|--requirement)[ =]?\s*(\S+)", line)
            if inc:
                self.requirements(os.path.normpath(os.path.join(self.dir(path), inc[1])).replace(os.sep, "/"))
            elif re.match(r"(?:-i|--index-url|--extra-index-url)\b", line):
                self.private["py"] = self.private["py"] or "pypi.org" not in line
            elif line and not line.startswith("#"):
                line = re.sub(r"^(?:-e|--editable)[ =]\s*", "", line)
                self.add_req(re.split(r"\s+--hash", line)[0] if "#" not in line or "egg=" in line else re.split(r"\s#", line)[0]
                             + (" # not directly required" if "not directly required" in line else ""), kind, path, scope, pinned)

    def pyproject(self, path):
        d = load_toml(self.files[path])
        tool = d.get("tool") or {}
        project, poetry = d.get("project") or {}, tool.get("poetry") or {}
        if not (project or poetry or d.get("dependency-groups") or d.get("build-system")):
            return
        scope = self.scope("py", path)
        for n in (project.get("name"), poetry.get("name")):
            if n:
                self.names["py"].add(norm(n))
        sources = {norm(k) for k in ((tool.get("uv") or {}).get("sources") or {})}
        start = len(self.deps)
        add = lambda items, kind: [self.add_req(x, kind, path, scope) for x in items or [] if isinstance(x, str)]
        add((d.get("build-system") or {}).get("requires"), "build")
        add(project.get("dependencies"), "prod")
        for g, items in (project.get("optional-dependencies") or {}).items():
            add(items, group_kind(g, True))
        for g, items in (d.get("dependency-groups") or {}).items():
            add(items, group_kind(g))
        add((tool.get("uv") or {}).get("dev-dependencies"), "dev")
        for items in ((tool.get("pdm") or {}).get("dev-dependencies") or {}).values():
            add(items, "dev")
        for g, env in ((tool.get("hatch") or {}).get("envs") or {}).items():
            add((env.get("dependencies") or []) + (env.get("extra-dependencies") or []), "dev")
        tables = [(poetry.get("dependencies"), "prod"), (poetry.get("dev-dependencies"), "dev"), ((tool.get("pixi") or {}).get("dependencies"), "conda")]
        tables += [(g.get("dependencies"), group_kind(n)) for n, g in (poetry.get("group") or {}).items()]
        for table, kind in tables:
            for name, spec in (table or {}).items():
                if name == "python":
                    continue
                specs = spec if isinstance(spec, list) else [spec]
                info = {k: v for s in specs if isinstance(s, dict) for k, v in s.items()}
                k = "optional" if info.get("optional") else "prod" if kind == "conda" else kind
                self.deps.append(Dep("py", name, k, path, scope, kind != "conda" and not {"git", "path", "url", "source"} & set(info),
                                     bool({"python", "markers", "platform"} & set(info)), map(norm, info.get("extras") or [])))
        if "dependencies" in (project.get("dynamic") or []):
            dyn = (((tool.get("setuptools") or {}).get("dynamic") or {}).get("dependencies") or {}).get("file")
            targets = [os.path.normpath(os.path.join(self.dir(path), f)) for f in ([dyn] if isinstance(dyn, str) else dyn or [])]
            for t in targets:
                self.requirements(t, "prod")
            if not targets or any(t not in self.files for t in targets):
                self.unsure[scope] = f"{path} computes its dependencies at build time"
        for dep in self.deps[start:]:
            dep.lookup = dep.lookup and dep.key not in sources
        if (tool.get("uv") or {}).get("index") or poetry.get("source") or (tool.get("pdm") or {}).get("source"):
            self.private["py"] = True

    def pipfile(self, path):
        d, scope = load_toml(self.files[path]), self.scope("py", path)
        for table, kind in (("packages", "prod"), ("dev-packages", "dev")):
            for name, spec in (d.get(table) or {}).items():
                info = spec if isinstance(spec, dict) else {}
                self.deps.append(Dep("py", name, kind, path, scope, not {"git", "path", "file"} & set(info), "markers" in info, map(norm, info.get("extras") or [])))
        self.private["py"] |= any("pypi.org" not in s.get("url", "") for s in d.get("source") or [])

    def setup_cfg(self, path):
        c = configparser.RawConfigParser(strict=False)
        c.read_string(self.files[path])
        if not (c.has_section("options") or c.has_section("metadata") or c.has_section("options.extras_require")):
            return
        scope = self.scope("py", path)
        if c.has_option("metadata", "name"):
            self.names["py"].add(norm(c.get("metadata", "name")))
        opts = [(c.get("options", k, fallback=""), kind) for k, kind in (("install_requires", "prod"), ("setup_requires", "build"), ("tests_require", "dev"))]
        if c.has_section("options.extras_require"):
            opts += [(v, group_kind(k, True)) for k, v in c.items("options.extras_require")]
        for text, kind in opts:
            if text.strip().startswith("file:"):
                for f in text.strip()[5:].split(","):
                    self.requirements(os.path.normpath(os.path.join(self.dir(path), f.strip())), kind)
                continue
            for line in text.splitlines():
                self.add_req(line, kind, path, scope)

    def setup_py(self, path):
        try:
            tree = ast.parse(self.files[path])
        except SyntaxError as e:
            raise ValueError(str(e))
        call = next((n for n in ast.walk(tree) if isinstance(n, ast.Call) and getattr(n.func, "attr", getattr(n.func, "id", "")) == "setup"), None)
        if not call:
            return
        scope = self.scope("py", path)
        known = {t.id: n.value for n in tree.body if isinstance(n, ast.Assign) for t in n.targets if isinstance(t, ast.Name)}

        def value(node, depth=0):
            if isinstance(node, ast.Name) and node.id in known and depth < 5:
                return value(known[node.id], depth + 1)
            if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
                return [value(x, depth) for x in node.elts]
            if isinstance(node, ast.Dict):
                return {value(k, depth): value(v, depth) for k, v in zip(node.keys, node.values) if k is not None}
            if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
                return value(node.left, depth) + value(node.right, depth)
            return ast.literal_eval(node)
        for kw in call.keywords:
            kind = {"install_requires": "prod", "setup_requires": "build", "tests_require": "dev", "extras_require": "extras", "name": "name"}.get(kw.arg)
            if not kind and kw.arg is not None:
                continue
            try:
                v = value(kw.value)
            except (ValueError, TypeError, SyntaxError):
                if kind != "name":
                    self.unsure[scope] = f"{path} computes its dependencies when it runs"
                continue
            if kind == "name":
                self.names["py"].add(norm(str(v)))
            elif kind == "extras" and isinstance(v, dict):
                for g, items in v.items():
                    for x in [items] if isinstance(items, str) else items:
                        self.add_req(x, group_kind(str(g), True), path, scope)
            elif kind:
                for x in v.splitlines() if isinstance(v, str) else v:
                    self.add_req(x, kind, path, scope)

    def tox(self, path):
        scope, on = self.scope("py", path), False
        for line in self.files[path].splitlines():
            m = re.match(r"(\w+)\s*=\s*(.*)", line)
            if m or line.startswith("["):
                on = bool(m) and m[1] in ("deps", "requires")
                line = m[2] if m else ""
            line = re.sub(r"^\s*[\w{},.!-]+:\s*", "", line)
            if on and line.strip() and not line.strip().startswith(("-", "#", "{")):
                self.add_req(line, "dev", path, scope, True)

    def conda(self, path):
        scope, on = self.scope("py", path), False
        for line in self.files[path].splitlines():
            if re.match(r"\w", line):
                on = line.startswith("dependencies:")
            m = re.match(r"\s*-\s*[\"']?(?:[\w-]+::)?([A-Za-z0-9][\w.-]*)(?!\S*:)", line)
            if on and m and m[1] not in ("python", "pip"):
                self.deps.append(Dep("py", m[1], "prod", path, scope, False))

    def package_json(self, path):
        d = json.loads(self.files[path])
        scope = self.scope("js", path)
        if d.get("name"):
            self.names["js"].add(d["name"])
        for field, kind in (("dependencies", "prod"), ("optionalDependencies", "optional"), ("peerDependencies", "peer"), ("devDependencies", "dev")):
            for name, spec in (d.get(field) or {}).items():
                spec = str(spec)
                alias = re.match(r"npm:((?:@[^/@]+/)?[^@]+)", spec)
                self.deps.append(Dep("js", name, kind, path, scope, not re.match(r"(?:file|link|workspace|portal|patch|git|github|gitlab|bitbucket|https?|catalog)\b.*[:/]|[\w.-]+/[\w.-]+", spec) or spec.startswith("catalog:"),
                                     real=alias[1] if alias else None))
        for block in ((d.get("jest") or {}).get("moduleNameMapper"), d.get("_moduleAliases"), d.get("imports"), d.get("alias")):
            for k in block or {}:
                self.aliases.append((scope, re.sub(r"[\^$()*?+|\\].*", "", k.lstrip("^")).rstrip("/"), True))
        everything = set(d.get("dependencies") or {}) | set(d.get("devDependencies") or {})
        if d.get("private") and everything & {"vite", "webpack", "next", "rollup", "parcel", "esbuild", "react-scripts", "nuxt", "astro", "@sveltejs/kit", "@angular/cli", "gatsby", "tsup", "@rspack/core", "expo"}:
            self.bundled.add(scope)

    def tsconfig(self, path):
        opts = (load_jsonc(self.files[path]) or {}).get("compilerOptions") or {}
        d = self.dir(path)
        if opts.get("baseUrl"):
            base = os.path.normpath(os.path.join(d, opts["baseUrl"])).replace(os.sep, "/")
            self.bases.append((d, "" if base == "." else base))
        for k in opts.get("paths") or {}:
            if k != "*":
                self.aliases.append((d, k[:-1] if k.endswith("*") else k, k.endswith("*")))

    def npmrc(self, text):
        for line in text.splitlines():
            m = re.match(r"\s*(?:(@[\w.-]+):)?registry\s*[= ]\s*(\S+)|\s*npmRegistryServer:\s*(\S+)", line)
            if m and "registry.npmjs.org" not in (m[2] or m[3]) and "yarnpkg.com" not in (m[2] or m[3]):
                if m[1]:
                    self.private_scopes.add(m[1])
                else:
                    self.private["js"] = True
            m = re.match(r"\s{2}[\"']?([\w.-]+)[\"']?:\s*$", line)
            if m and "npmScopes:" in text:
                self.private_scopes.add("@" + m[1])


# ---------------------------------------------------------------- imports

class Use:
    """One import. mode: must, maybe (behind a condition), guard (failure is handled), env (platform or version), type."""

    def __init__(self, lang, path, line, name, mode="must", full=(), spec=None):
        self.lang, self.path, self.line, self.name, self.mode, self.full, self.spec = lang, path, line, name, mode, full or (name,), spec or name
        self.lazy = False
        self.idle = False        # the file never uses the name


CATCHES = {"ImportError", "ModuleNotFoundError", "Exception", "BaseException"}


def py_imports(path, text):
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        tree = ast.parse(text)
    uses, probed, inside = [], set(), []
    docs = {id(n.value) for n in ast.walk(tree) if isinstance(n, ast.Expr)}
    named = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)}
    for n in ast.walk(tree):     # quoted annotations, __all__ and lookups by name
        if isinstance(n, ast.Constant) and isinstance(n.value, str) and id(n) not in docs and len(n.value) < 200:
            named.update(re.findall(r"\w+", n.value))
    lines = text.splitlines()

    def idle(node):
        """True when nothing in the file refers to what this import binds."""
        last = getattr(node, "end_lineno", node.lineno)
        if path.endswith(("__init__.py", ".pyi")) or "noqa" in " ".join(lines[node.lineno - 1:last]):
            return False
        bound = {a.asname or a.name.split(".")[0] for a in node.names}
        return "*" not in bound and not any(a.asname == a.name for a in node.names) and not bound & named
    idents = lambda node: {getattr(n, "attr", getattr(n, "id", None)) for n in ast.walk(node)}

    def walk(node, mode):
        if isinstance(node, ast.Import):
            for a in node.names:
                uses.append(Use("py", path, node.lineno, a.name.split(".")[0], mode, (a.name,)))
                uses[-1].idle = idle(ast.copy_location(ast.Import(names=[a]), node))
        elif isinstance(node, ast.ImportFrom):
            if not node.level and node.module:
                uses.append(Use("py", path, node.lineno, node.module.split(".")[0], mode, tuple(f"{node.module}.{a.name}" for a in node.names)))
                uses[-1].idle = idle(node)
        elif isinstance(node, ast.Try) or type(node).__name__ == "TryStar":
            caught = any(h.type is None or idents(h.type) & CATCHES for h in node.handlers)
            for part in (node.body, node.handlers, node.orelse):
                for n in part:
                    walk(n, "guard" if caught and mode != "type" else mode)
            for n in node.finalbody:
                walk(n, mode)
        elif isinstance(node, ast.If):
            ids = idents(node.test)
            inner = other = mode
            if mode in ("must", "maybe"):
                if "TYPE_CHECKING" in ids or (isinstance(node.test, ast.Constant) and not node.test.value):
                    inner = "type"
                elif ids & {"version_info", "platform", "find_spec", "python_implementation", "implementation", "system", "PY2", "PY3", "hexversion"} or {"os", "name"} <= ids:
                    inner = other = "env"
                elif "__name__" not in ids:
                    inner = other = "maybe"
            for n in node.body:
                walk(n, inner)
            for n in node.orelse:
                walk(n, other)
        else:
            if isinstance(node, (ast.With, ast.AsyncWith)) and any("suppress" in idents(i.context_expr) and idents(i.context_expr) & CATCHES for i in node.items):
                mode = "guard"
            func = isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            start = len(uses)
            for n in ast.iter_child_nodes(node):
                if isinstance(n, (ast.stmt, ast.excepthandler)) or type(n).__name__ == "match_case":
                    walk(n, mode)
            if func:
                inside.extend(uses[start:])

    walk(tree, "type" if path.endswith(".pyi") else "must")
    for n in ast.walk(tree):
        if isinstance(n, ast.Call) and n.args and isinstance(n.args[0], ast.Constant) and isinstance(n.args[0].value, str):
            fn, arg = getattr(n.func, "attr", getattr(n.func, "id", "")), n.args[0].value
            if fn in ("importorskip", "find_spec"):
                probed.add(arg.split(".")[0])
            if fn in ("import_module", "__import__", "importorskip") and re.match(r"[A-Za-z_]\w*(\.\w+)*$", arg):
                uses.append(Use("py", path, n.lineno, arg.split(".")[0], "maybe", (arg,)))
    for u in inside:
        u.lazy = True
    for u in uses:
        if u.name in probed and u.mode in ("must", "maybe"):
            u.mode = "guard"
    return uses


def js_tokens(src):
    """Blank out comments, regexes and templates; swap each string for a numbered marker."""
    out, strings, i, n = [], [], 0, len(src)
    last = ""

    def template(j):
        depth = 0
        while j < n:
            c = src[j]
            if c == "\\":
                j += 1
            elif depth == 0 and c == "`":
                return j
            elif depth == 0 and src.startswith("${", j):
                depth, j = 1, j + 1
            elif depth:
                if c == "`":
                    j = template(j + 1)
                    if j < 0:
                        return -1
                depth += (c == "{") - (c == "}")
            j += 1
        return -1

    while i < n:
        c = src[i]
        if c == "/" and src.startswith("//", i):
            end = src.find("\n", i)
            i = n if end < 0 else end
            continue
        if c == "/" and src.startswith("/*", i):
            end = src.find("*/", i + 2)
            if end > 0:
                out.append(" " + "\n" * src.count("\n", i, end))
                i = end + 2
                continue
        if c in "\"'":
            m = re.compile(r"%s((?:[^%s\\\n]|\\.|\\\n)*)%s" % (c, c, c)).match(src, i)
            if m:
                out.append("\0%d\0" % len(strings) + "\n" * m.group().count("\n"))
                strings.append(m[1])
                last, i = "\0", m.end()
                continue
        elif c == "`":
            end = template(i + 1)
            if end > 0:
                body = src[i + 1:end]
                out.append("\0%d\0" % len(strings) + "\n" * body.count("\n"))
                strings.append(body if "${" not in body else "")
                last, i = "\0", end + 1
                continue
        elif c == "/" and (last in "(,=:[!&|?{;+-*%~^" or re.search(r"(?:\b(?:return|typeof|case|in|of|do|else|void|delete|throw|new|await|yield)|=>)\s*$", "".join(out[-12:]))):
            m = re.compile(r"/(?![*/])(?:[^/\\\[\n]|\\.|\[(?:[^\]\\\n]|\\.)*\])+/[a-z]*").match(src, i)
            if m:
                out.append("0")
                last, i = "0", m.end()
                continue
        out.append(c)
        if not c.isspace():
            last = c
        i += 1
    return "".join(out), strings


def js_blocks(code):
    """Ranges of try bodies and if branches."""
    pairs, stack = {}, []
    for m in re.finditer(r"[{}()]", code):
        if m[0] in "{(":
            stack.append((m[0], m.start()))
        elif stack and stack[-1][0] == ("{" if m[0] == "}" else "("):
            pairs[stack.pop()[1]] = m.start()
    tries = [(m.end() - 1, pairs.get(m.end() - 1, 0)) for m in re.finditer(r"\btry\s*\{", code)]
    ifs = []
    for m in re.finditer(r"\bif\s*\(", code):
        close = pairs.get(m.end() - 1)
        if close:
            b = re.compile(r"\s*(\{)?").match(code, close + 1)
            ifs.append((close, pairs.get(b.start(1), 0) if b[1] else (code.find("\n", close) % (len(code) + 1))))
    return tries, ifs


S = r"\0(\d+)\0"
JS_IMPORT = [
    (re.compile(r"(?<![\w$.])import\s*((?:(?:type|typeof)\b(?!\s*(?:from\b|,)))?)([^;()\0=]*?)\bfrom\s*" + S), "static"),
    (re.compile(r"(?<![\w$.])export\s*((?:type\b)?)\s*(\*(?:\s*as\s+[\w$]+)?|\{[^}]*\})\s*from\s*" + S), "static"),
    (re.compile(r"(?<![\w$.])()()import\s*" + S), "static"),
    (re.compile(r"(?<![\w$.])()()import\s*\(\s*" + S), "dynamic"),
    (re.compile(r"(?<![\w$.])()()require(?:\s*\.\s*resolve)?\s*\(\s*" + S + r"\s*[,)]"), "require"),
    (re.compile(r"\b()()(?:jest|vi)\s*\.\s*(?:mock|doMock|unmock|requireActual|importActual)\s*(?:<[^>]*>)?\(\s*" + S), "mock"),
]


def js_idle(clause, text):
    """True when none of the names in an import clause appear anywhere else in the file."""
    clause = re.sub(r"[\w$]+\s*(?:\bas\b|:)\s*", "", clause)
    names = set(re.findall(r"[A-Za-z_$][\w$]*", clause)) - {"type", "typeof"}
    for n in names:
        kebab = re.sub(r"(?<!^)(?=[A-Z])", "-", n).lower()
        if n == "React" or len(re.findall(r"(?<![\w$])%s(?![\w$])" % re.escape(n), text)) > 1 or ("-" in kebab and "<" + kebab in text):
            return False
    return bool(names)


def js_imports(path, text):
    whole = text
    if path.endswith((".vue", ".svelte", ".astro")):
        keep = [(m.start(1), m.end(1)) for m in re.finditer(r"<script\b[^>]*>(.*?)</script>", text, re.S | re.I)]
        front = re.match(r"---\n(.*?)\n---", text, re.S) if path.endswith(".astro") else None
        keep += [(front.start(1), front.end(1))] if front else []
        text = "".join(c if c == "\n" or any(a <= i < b for a, b in keep) else " " for i, c in enumerate(text))
    if text.startswith("#!"):
        text = "//" + text
    code, strings = js_tokens(text)
    tries, ifs = js_blocks(code)
    uses, local_define = [], re.search(r"\bfunction\s+require\s*\(", code)
    for rx, how in JS_IMPORT:
        if how == "require" and local_define:
            continue
        for m in rx.finditer(code):
            spec, at = strings[int(m[3])], m.start()
            mode = "must"
            braces = re.match(r"\s*\{([^}]*)\}\s*$", m[2])
            if path.endswith((".d.ts", ".d.mts", ".d.cts")) or m[1].strip() or (braces and braces[1].strip() and all(re.match(r"\s*(?:type\s+\w|$)", p) for p in braces[1].split(","))):
                mode = "type"
            elif how == "mock":
                mode = "guard"
            elif how == "dynamic" and re.match(r"\s*\)\s*\.\s*(?!then\b|catch\b|finally\b)\w", code[m.end():m.end() + 40]):
                mode = "type"
            elif how != "static" and (any(a < at < b for a, b in tries) or re.match(r"\s*\)\s*\.catch\b", code[m.end():m.end() + 40])):
                mode = "guard"
            elif how != "static" and any(a < at < b for a, b in ifs):
                mode = "maybe"
            uses.append(Use("js", path, code.count("\n", 0, m.start(3)) + 1, spec, mode, spec=spec))
            before = re.search(r"\b(?:const|let|var)\s+([\w$]+|\{[^{}]*\})\s*=\s*$", code[max(0, at - 300):at]) if how == "require" else None
            clause = m[2] if how == "static" and code.startswith("import", at) else before[1] if before else ""
            uses[-1].idle = bool(clause) and js_idle(clause, whole)
    return uses


def js_package(spec):
    """Package name for an import path, or None when it cannot be an npm package."""
    spec = spec.split("!")[-1].split("?")[0]
    if spec.startswith("npm:"):
        spec = re.sub(r"(?<=.)@[^/]*", "", spec[4:]) if not spec.startswith("npm:@") else re.sub(r"^(@[^/]+/[^/@]+)@[^/]*", r"\1", spec[4:])
    if not spec or spec[0] in "./#~$\\" or re.match(r"[A-Za-z][\w+.-]*:", spec):
        return None
    m = re.match(r"(@[a-z0-9~*._-][a-z0-9._-]*/[A-Za-z0-9~._-]+|[A-Za-z0-9~_-][\w.~-]*)(?:/|$)", spec)
    return m[1] if m else None


# ---------------------------------------------------------------- installed packages, read from disk only

class Installed:
    def __init__(self, root, scopes):
        import importlib.metadata as md
        self.root, self.provides, self.requires, self.known = root, {}, {}, set()
        venvs = [p for s in {""} | scopes for v in (".venv", "venv", "env") for p in (root / s / v).glob("lib/python*/site-packages")]
        venvs += [Path(p) for p in [os.environ.get("VIRTUAL_ENV", "")] if p for p in Path(p).glob("lib/python*/site-packages")]
        dists = md.distributions(path=[str(p) for p in venvs]) if venvs else md.distributions()
        for d in dists:
            try:
                name = norm(d.metadata["Name"] or "")
                tops = (d.read_text("top_level.txt") or "").split()
                if not tops:
                    tops = {f.parts[0].split(".")[0] for f in d.files or [] if f.suffix in (".py", ".so", ".pyd") and not f.parts[0].endswith((".dist-info", ".data")) and f.parts[0] != ".."}
                self.requires[name] = {norm(r[0]) for r in (parse_req(x) for x in d.requires or [] if "extra ==" not in x) if r}
            except Exception:
                continue
            self.known.add(name)
            for t in tops:
                self.provides.setdefault(t, set()).add(name)

    def js_requires(self, scope, name):
        for d in [scope, *[p.as_posix() for p in PurePosixPath(scope or ".").parents], ""]:
            p = self.root / d / "node_modules" / name / "package.json"
            if p.is_file():
                try:
                    j = json.loads(p.read_text("utf-8", "replace"))
                    return set(j.get("dependencies") or {}) | set(j.get("peerDependencies") or {})
                except (ValueError, OSError, TypeError):
                    return set()
        return set()


# ---------------------------------------------------------------- comparison

def py_candidates(use, installed):
    """Packages that could provide this import, surest first, and whether the name is in our table."""
    top, out = use.name, []
    for full in use.full:
        parts = full.split(".")
        if top == "google" and len(parts) > 1:
            hit = GOOGLE.get(".".join(parts[1:3])) or GOOGLE.get(parts[1])
            if hit:
                out.append(hit)
            elif len(parts) > 2:
                out.append("-".join(["google", parts[1], re.sub(r"_v\d\w*$", "", parts[2])]))
        if top == "airflow" and parts[1:2] == ["providers"]:
            out += ["-".join(["apache-airflow-providers", *parts[2:k]]) for k in range(len(parts), 2, -1)]
        if top in NAMESPACES or len(parts) > 1:
            out += ["-".join(parts[:k]) for k in range(min(len(parts), 5), 1, -1)]
    if top == "opentelemetry":
        out.append("opentelemetry-api")
    out += PROVIDERS.get(top, [])
    if installed and top not in NAMESPACES:
        out += sorted(installed.provides.get(top, ()))
    out.append(top)
    return [norm(x) for x in dict.fromkeys(out)]


def best_name(use, cands, installed):
    """The one package to suggest."""
    if use.name in NAMESPACES and cands[0] != norm(use.name):
        return cands[0]
    known = PROVIDERS.get(use.name) or sorted(installed.provides.get(use.name, ()))
    return known[0] if known else use.name


AFFIX = re.compile(r"^(?:python3?|py|lib)-|-(?:python3?|py|sdk|client|binary|lib|api|bin|core|cpu|gpu|headless|official|driver|c)$")


def loose(dist, top):
    """python-foo, foo-client and pyfoo usually provide foo."""
    t = squash(top)
    return squash(dist) == t or squash(AFFIX.sub("", dist)) == t or squash(dist) == "py" + t


def in_folder(rx, path, scopes):
    """Match against the path from the project root and from each package folder."""
    return any(rx.search(path[len(s) + 1 if s else 0:]) for s in scopes | {""} if under(path, s))


def under(path, scope):
    return not scope or path.startswith(scope + "/")


def idle_note(uses):
    idle = [u for u in uses if u.idle]
    if not idle:
        return ""
    if len(idle) == len(uses):
        return "; the import is never used, so delete it unless it is there for a side effect"
    return f"; never used in {', '.join(dict.fromkeys(u.path for u in idle[:3]))}"


class Finding:
    def __init__(self, level, kind, lang, name, text, places=(), scope=""):
        self.level, self.kind, self.lang, self.name, self.text, self.places = level, kind, lang, name, text, list(places)
        self.id = (kind, lang, name, scope)
        self.ask, self.typo, self.absent = None, None, False   # registry name, declared near-match, not on the registry

    def as_dict(self):
        return {"level": {"problem": "problem", "flag": "check"}.get(self.level, "check"), "fails": self.level != "check", "kind": self.kind, "language": self.lang, "name": self.name, "message": self.text, "places": self.places}


class Analysis:
    def __init__(self, root, files, strict=True, unused_dev=False):
        self.root, self.files = root, files
        self.p = Project(files, strict)
        self.installed = Installed(root, self.p.scopes["py"])
        self.uses, self.unread, self.count = [], [], {"py": 0, "js": 0}
        self.findings, self.renamed, self.guarded, self.uncovered = [], {}, {}, {}
        self.ask, self.used, self.unused_dev = {}, set(), unused_dev
        self.py_index()
        self.js_files = {re.sub(r"(?:\.d)?\.[cm]?[jt]sx?$|\.(?:vue|svelte|astro|json|css|scss)$", "", f) for f in files}
        self.js_dirs = {d.as_posix() for f in files for d in PurePosixPath(f).parents}
        inline = {}
        for path, text in files.items():
            if path.endswith((".py", ".pyi")):
                lang, fn = "py", py_imports
                m = re.search(r"^# /// script\n((?:#(?: .*)?\n)+?)# ///$", text, re.M)
                if m:
                    try:
                        inline[path] = [norm(r[0]) for r in map(parse_req, load_toml(re.sub(r"^# ?", "", m[1], flags=re.M)).get("dependencies") or []) if r]
                    except ValueError as e:
                        self.unread.append((path, f"script header: {e}"))
            elif path.endswith(JS_EXT):
                lang, fn = "js", js_imports
            else:
                continue
            try:
                self.uses += fn(path, text)
                self.count[lang] += 1
            except (SyntaxError, ValueError, RecursionError) as e:
                self.unread.append((path, f"{getattr(e, 'msg', None) or type(e).__name__} at line {getattr(e, 'lineno', '?')}"))
        self.inline = inline
        self.compare()
        self.find_unused()
        self.wrong_names()

    def py_index(self):
        self.py_paths, self.py_anywhere = set(), {}
        for f in self.files:
            if f.endswith((".py", ".pyi", ".pyx")):
                p = PurePosixPath(f)
                self.py_paths.add(f.rsplit(".", 1)[0])
                self.py_anywhere.setdefault(p.name.split(".")[0], set()).add(f)
                for d in p.parents:
                    if d.name:
                        self.py_paths.add(d.as_posix())
                        self.py_anywhere.setdefault(d.name, set()).add(f)

    def py_local(self, use):
        """True, False, or 'elsewhere' when a file has that name but is not on an obvious path."""
        name, me = use.name, use.path.rsplit(".", 1)[0]
        if norm(name).strip("-") in self.p.names["py"] or squash(name) in {squash(n) for n in self.p.names["py"]} or re.search(r"_pb2(?:_grpc)?$", name):
            return True
        folders = [d.as_posix() if d.as_posix() != "." else "" for d in PurePosixPath(use.path).parents]
        folders += [x for s in {""} | self.p.scopes["py"] if under(use.path, s) for x in (s, f"{s}/src".strip("/"), f"{s}/lib".strip("/"), f"{s}/python".strip("/"))]
        for d in dict.fromkeys(folders):
            full = f"{d}/{name}".strip("/")
            if full in self.py_paths and full != me:
                if d and f"{d}/__init__" in self.py_paths and self.famous(name):
                    continue
                return True
            real = self.root / full
            if any(real.parent.glob(name + ".*.so")) or real.with_suffix(".py").is_file() and full != me or (real.is_dir() and any(real.glob("*.py"))):
                return True
        others = {f for f in self.py_anywhere.get(name, ()) if f.rsplit(".", 1)[0] != me}
        return "elsewhere" if others and self.famous(name) else bool(others)

    @staticmethod
    def famous(name):
        return name in PROVIDERS or norm(name) in POPULAR_PY

    def js_local(self, use, pkg):
        spec = use.spec.split("?")[0]
        if spec.split("/")[0] in ("@", "~", "") or pkg in self.p.names["js"]:
            return True
        for d, prefix, wild in self.p.aliases:
            if under(use.path, d) and prefix and (spec == prefix or (wild and (spec.startswith(prefix) if prefix.endswith(("/", "-", "@", "~")) else spec.startswith(prefix + "/")))):
                return True
        scopes = [s for s in self.p.scopes["js"] | {""} if under(use.path, s)]
        bases = [b for d, b in self.p.bases if under(use.path, d)] + [x for s in scopes for x in ((s, f"{s}/src".strip("/"), f"{s}/app".strip("/")) if "/" in spec else (s,))]
        for b in bases:
            full = f"{b}/{spec}".strip("/")
            if re.sub(r"\.[cm]?[jt]sx?$", "", full) in self.js_files or full in self.js_dirs:
                return True
        deps = {d.name for d in self.p.deps if d.lang == "js"}
        if re.match(r"@(?:theme|site|generated|docusaurus)(?:-\w+)?/", spec) and any(d.startswith("@docusaurus/") for d in deps):
            return True
        head = spec.split("/")[0]
        rx = re.compile(r"""["']?\^?%s/?\*?(?:\(\.\*\))?\$?["']?\s*[:,\]]""" % re.escape(head if head.startswith("@") else pkg))
        for f, text in self.files.items():
            if re.search(r"(?:^|/)(?:(?:vite|vitest|webpack|rollup|jest|babel|metro|next|nuxt|astro|svelte|craco|esbuild)[\w.-]*\.(?:[cm]?[jt]s|json)|\.babelrc(?:\.js(?:on)?)?)$", f) and "alias" in text + "alias" * ("moduleNameMapper" in text) and rx.search(text):
                return True
        return False

    def installed_by_script(self, name):
        rx = re.compile(r"\b(?:pip3?|uv|npm|pnpm|yarn|bun|conda)\s+(?:pip\s+)?(?:install|add|i)\b[^\n]*[\s\"']%s(?=[\s\"'=<>@\[]|$)" % re.escape(name), re.I | re.M)
        return next((f for f, t in self.files.items() if CONFIG_TEXT.search(f) and rx.search(re.sub(r"\\\n", " ", t))), None)

    def compare(self):
        by_lang = {l: [d for d in self.p.deps if d.lang == l] for l in ("py", "js")}
        missing, devonly, transit = {}, {}, {}
        for u in self.uses:
            if u.lang == "py":
                if u.name in STDLIB:
                    continue
                pkg, cands = None, py_candidates(u, self.installed)
            else:
                pkg = js_package(u.spec)
                if pkg is None or u.spec.split("?")[0] in NODE or (pkg in NODE and not any(d.name == pkg for d in by_lang["js"])):
                    continue
                cands = [pkg]
            if u.lang == "py" and norm(u.name) in self.p.names["py"]:
                continue
            deps = by_lang[u.lang]
            here = [d for d in deps if under(u.path, d.scope)]
            hits = [d for d in deps if d.key in cands]
            if u.lang == "py" and not hits:
                hits = [d for d in deps if loose(d.key, u.name)]
            if u.lang == "js" and not [h for h in hits if h in here]:
                types = "@types/" + pkg.replace("@", "").replace("/", "__")
                if u.mode == "type" or pkg in HOST_JS:
                    hits += [d for d in deps if d.name == types]
            self.used |= {d.key for d in hits}
            if any(c in self.inline.get(u.path, ()) for c in cands):
                continue
            near = [h for h in hits if h in here]
            side = "test" if TEST_PATH.search(u.path) else "side" if in_folder(SIDE_PATH, u.path, self.p.scopes[u.lang]) else "prod"
            if near:
                if u.lang == "py" and near[0].key != norm(u.name):
                    self.renamed[u.name] = near[0].name
                if all(d.kind in ("dev", "build") for d in near) and side == "prod" and u.mode in ("must", "maybe"):
                    nearest = max((s for s in self.p.scopes[u.lang] if under(u.path, s)), key=len)
                    level = "check" if u.mode == "maybe" or in_folder(UNCLEAR_PATH, u.path, self.p.scopes[u.lang]) or (u.lang == "js" and (nearest in self.p.bundled or not under(near[0].src, nearest))) or near[0].kind == "build" or self.p.unsure.get(near[0].scope) else "problem"
                    devonly.setdefault((u.lang, near[0].name, near[0].scope), []).append((u, near[0], level))
                continue
            local = self.py_local(u) if u.lang == "py" else self.js_local(u, pkg)
            if local is True:
                continue
            if u.lang == "py" and u.path.endswith("setup.py") and u.name in ("setuptools", "pip", "wheel", "Cython", "numpy", "pkg_resources"):
                continue
            if u.name == "_typeshed":
                continue
            label = pkg or best_name(u, cands, self.installed)
            scopes = [s for s in self.p.scopes[u.lang] if under(u.path, s)]
            if u.mode in ("guard", "env"):
                self.guarded.setdefault((u.lang, label), u)
                continue
            if not scopes:
                self.uncovered.setdefault(u.lang, {}).setdefault(label, u)
                continue
            scope = max(scopes, key=len)
            missing.setdefault((u.lang, u.name if u.lang == "py" else pkg, label, scope), []).append((u, side, hits, local, here))
        for (lang, name, label, scope), rows in sorted(missing.items()):
            self.report_missing(lang, name, label, scope, rows)
        for (lang, name, scope), rows in sorted(devonly.items()):
            level = "problem" if any(r[2] == "problem" for r in rows) else "check"
            dep = rows[0][1]
            why = "" if level == "problem" else "; fine if a bundler builds it in" if lang == "js" else "; it may be available anyway"
            what = "needed to build" if dep.kind == "build" else "a development dependency"
            why += idle_note([u for u, _, _ in rows])
            self.findings.append(Finding(level, "dev-only", lang, name, f"{name} is imported in production code but is only {what} in {dep.src}{why}", [f"{u.path}:{u.line}" for u, _, _ in rows], scope))

    def report_missing(self, lang, name, label, scope, rows):
        uses, here = [r[0] for r in rows], rows[0][4]
        elsewhere = next((h for r in rows for h in r[2]), None)
        shown = name if norm(name) == norm(label) or lang == "js" else f"{name} (package {label})"
        where = ", ".join(dict.fromkeys(d.src for d in here)) or next((m for m in self.p.manifests if Project.dir(m) == scope), "any manifest")
        where = where if where.count(",") < 3 else ", ".join(where.split(", ")[:3]) + " and others"
        level, why = "problem", ""
        cands = {norm(label), norm(name)} if lang == "py" else {label}
        carrier = next((d.name for d in here if (lang == "py" and (cands & (set(BRINGS.get(d.key, ())) | self.installed.requires.get(d.key, set())) or cands & d.extras))
                        or (lang == "js" and (label in JS_BRINGS.get(d.name, ()) or label in self.installed.js_requires(d.scope, d.name)))), None)
        near_ns = next((d.name for d in here if lang == "py" and name in NAMESPACES and d.key.startswith((norm(name) + "-", "apache-airflow"))), None)
        script = self.installed_by_script(label)
        if elsewhere:
            level, why = "check", f"declared only in {elsewhere.src}"
        elif carrier:
            level, why = "check", f"it arrives with {carrier}; declare it if you import it yourself"
        elif near_ns:
            level, why = "check", f"{near_ns} is declared and may include it"
        elif scope in self.p.unsure and lang == "py":
            level, why = "check", self.p.unsure[scope]
        elif name in (HOST_PY if lang == "py" else HOST_JS):
            level, why = "check", "usually supplied by the program that runs this code"
        elif script:
            level, why = "check", f"{script} installs it by hand"
        elif any(r[3] == "elsewhere" for r in rows):
            level, why = "check", "a file here has the same name, but it is also a well-known package"
        elif all(u.mode == "type" for u in uses):
            level, why = "check", "used for types only"
        elif all(u.mode == "maybe" for u in uses):
            level, why = "check", "imported only under a condition or by a computed import"
        elif all(r[1] == "side" for r in rows):
            level, why = "check", "used only in scripts, docs, examples or config"
        elif label in ("pytest", "nox", "setuptools") or name.startswith("_"):
            level, why = "check", "often supplied by the environment"
        near = self.near_miss({name, label}, lang, here)
        guess = lookalike(label, lang) if level == "problem" and not near else None
        if lang == "py" and name in PYTHON2:
            guess, why = None, "it is a Python 2 module that Python 3 does not have"
        if level == "problem" and not why and all(u.lazy and not u.idle for u in uses):
            why = "only inside functions, so it fails when they are called"
        text = f"{shown} is imported but not declared in {where}" + (f"; {why}" if why else "") + idle_note(uses) + (f". Did you mean {guess}?" if guess else "")
        if near:
            text = f"{shown} is imported but {near.src} declares {near.name}: typo?" + (f" ({why})" if why else "")
        finding = Finding(level, "typo" if near else "missing", lang, name, text, [f"{u.path}:{u.line}" for u in uses], scope)
        finding.ask, finding.typo = label, near and near.key
        self.findings.append(finding)
        if name not in PYTHON2:
            self.ask[(lang, label)] = "missing"

    def near_miss(self, names, lang, here):
        """A declared package that nothing imports and that is spelled almost the same."""
        for n in names:
            n = norm(n) if lang == "py" else n
            for d in here:
                if d.key not in self.used and not d.key.startswith(n + "-") and min(len(n), len(d.key)) >= 4 and distance(n, d.key) <= (2 if len(n) >= 8 else 1):
                    return d
        return None

    def find_unused(self):
        """Declared at runtime but never imported, named in a config file or quoted in code."""
        langs = {l for l in ("py", "js") if self.count[l]}
        rows = {}
        for d in self.p.deps:
            rows.setdefault((d.lang, d.key), []).append(d)
        texts = None
        for (lang, key), ds in sorted(rows.items()):
            kinds = {"prod", "optional"} | ({"dev"} if self.unused_dev else set())
            if lang not in langs or key in self.used or (lang, key) in {(f.lang, f.typo) for f in self.findings} or not any(d.kind in kinds for d in ds) or any(d.quiet or d.kind == "peer" for d in ds):
                continue
            if (TOOLS_PY if lang == "py" else TOOLS_JS).match(key) or key in self.p.names[lang] or key in (STDLIB if lang == "py" else NODE):
                continue
            if texts is None:
                texts = []
                for f, t in self.files.items():
                    if f.endswith("package.json"):
                        try:
                            t = json.dumps({k: v for k, v in json.loads(t).items() if not k.lower().endswith("dependencies") and k not in ("keywords", "description", "name", "resolutions", "overrides")})
                        except (ValueError, AttributeError):
                            t = ""
                    elif f.endswith("pyproject.toml"):
                        t = "\n".join(re.findall(r"^\s*(?:\[+tool\.[^\n]*|[\w-]+\s*=\s*\"[\w.]+:[\w.]+\"|(?:plugins|build-backend)\s*=[^\n]*)", t, re.M))
                    elif f in self.p.manifests or REQ_FILE.search(f):
                        t = ""
                    elif f.endswith((".py", *JS_EXT)):
                        t = "\n".join(re.findall(r"""["'`][^"'`\n]{1,120}["'`]""", t))
                    texts.append(t)
                texts = "\n".join(texts)
            words = {key, key.replace("-", "_"), ds[0].name} | {k for k, v in PROVIDERS.items() if key in v and lang == "py"} | (self.names_from(key) if lang == "py" else set())
            if any(re.search(r"(?<![\w-])%s(?![\w-])" % re.escape(w), texts, re.I) for w in words):
                continue
            if lang == "js" and key.startswith("@") and key.split("/")[0] in {n.split("/")[0] for n in self.p.names["js"]}:
                continue
            src = next(d for d in ds if d.kind in kinds).src
            self.findings.append(Finding("check", "unused", lang, ds[0].name, f"{ds[0].name} is declared in {src} but no import of it was found"))

    def names_from(self, key):
        return {t for t, ds in self.installed.provides.items() if key in ds}

    def wrong_names(self):
        for d in {(d.lang, d.key): d for d in self.p.deps if d.lookup and not d.quiet}.values():
            if d.lang == "py":
                right = {norm(k): v for k, v in PROVIDERS.items()}.get(d.key)
                if d.key in STDLIB:
                    self.findings.append(Finding("check", "built-in", "py", d.name, f"{d.name} is declared in {d.src} but is part of Python itself"))
                elif right and d.key not in right and d.key not in self.installed.known:
                    self.findings.append(Finding("check", "wrong-name", "py", d.name, f"{d.name} in {d.src} is an import name; the package is normally {right[0]}"))
            elif d.name in NODE_NOT_NPM:
                self.findings.append(Finding("check", "built-in", "js", d.name, f"{d.name} is declared in {d.src} but is part of Node itself"))


# ---------------------------------------------------------------- registries

def distance(a, b, limit=2):
    """Edits between two names; swapping two neighbours counts as one."""
    if abs(len(a) - len(b)) > limit:
        return limit + 1
    rows = [list(range(len(b) + 1))]
    for i, x in enumerate(a, 1):
        row = [i]
        for j, y in enumerate(b, 1):
            best = min(rows[-1][j] + 1, row[-1] + 1, rows[-1][j - 1] + (x != y))
            if i > 1 and j > 1 and x == b[j - 2] and a[i - 2] == y:
                best = min(best, rows[-2][j - 2] + 1)
            row.append(best)
        rows.append(row)
    return rows[-1][-1]


def lookalike(name, lang):
    pool = POPULAR_PY if lang == "py" else POPULAR_JS
    n = norm(name) if lang == "py" else name.lower()
    if n in pool or n in KNOWN_PY or len(n) < 4 or n.startswith("@"):
        return None
    best = min(((distance(n, p), p) for p in pool if len(p) > 3), default=(9, ""))
    return best[1] if best[0] <= (2 if len(n) >= 8 and len(best[1]) >= 7 else 1) else None


FEW_RELEASES = 5


def describe(row):
    if not row["exists"]:
        return f"{row['name']}: not on {'PyPI' if row['language'] == 'py' else 'npm'}"
    n = row["releases"]
    return f"{row['name']}: first published {row['first_published'] or 'unknown'}, {n} release{'s' * (n != 1)}" + ("  (few releases, look closer)" if n < FEW_RELEASES else "")


def merge(findings, flags, declared):
    """Put what the registry said into the finding about the same package."""
    for g in flags:
        host = next((f for f in findings if f.lang == g.lang and (f.typo == g.name or (f.ask == g.name and f.kind in ("missing", "typo")))), None)
        is_declared = (g.lang, g.name) in declared
        if host:
            gap = " " if host.text.endswith("?") else ". "
            if g.absent and not is_declared:
                host.text += gap + f"{'PyPI' if g.lang == 'py' else 'npm'} has no package called {g.name}: made up, or its package has another name"
                if host.level == "check" and host.name not in (HOST_PY if g.lang == "py" else HOST_JS):
                    host.level = "flag"
            else:
                host.text += gap + g.text
                host.level = "problem" if g.absent else "flag" if host.level == "check" and g.level != "check" else host.level
            host.absent = host.absent or g.absent and host.level == "problem"
            continue
        idle = next((f for f in findings if f.kind == "unused" and f.lang == g.lang and (norm(f.name) if g.lang == "py" else f.name) == g.name), None)
        if idle:
            findings.remove(idle)
            g.text += f". {idle.text}"
        findings.append(g)
    return findings


class Registry:
    def __init__(self, pypi, npm, new_days, timeout=20):
        self.pypi, self.npm, self.new_days, self.timeout = pypi.rstrip("/"), npm.rstrip("/"), new_days, timeout

    def fetch(self, url):
        for attempt in (0, 1):
            try:
                req = urllib.request.Request(url, headers={"Accept": "application/json", "User-Agent": "deps-check"})
                with urllib.request.urlopen(req, timeout=self.timeout) as r:
                    return json.loads(r.read())
            except urllib.error.HTTPError as e:
                if e.code in (404, 410):
                    return None
                error = f"HTTP {e.code}"
            except (OSError, ValueError) as e:
                error = str(getattr(e, "reason", e)) or type(e).__name__
        raise ConnectionError(error)

    def facts(self, lang, name):
        """None if there is no such package, else first date, release count and a note."""
        if lang == "py":
            d = self.fetch(f"{self.pypi}/pypi/{urllib.parse.quote(norm(name), safe='')}/json")
            if d is None:
                return None
            times = [f.get("upload_time_iso_8601") or f.get("upload_time") for fs in (d.get("releases") or {}).values() for f in fs]
            count, note = sum(1 for fs in (d.get("releases") or {}).values() if fs), ""
        else:
            d = self.fetch(f"{self.npm}/{urllib.parse.quote(name, safe='@')}")
            if d is None:
                return None
            versions, t = d.get("versions") or {}, d.get("time") or {}
            times, count = [t.get("created")], len(versions)
            note = "npm removed it for security reasons" if (d.get("dist-tags") or {}).get("latest", "").endswith("-security") else "every version was unpublished" if "unpublished" in t else ""
        times = sorted(filter(None, times))
        first = None
        if times:
            first = datetime.fromisoformat(times[0].replace("Z", "+00:00").split(".")[0].split("+")[0]).replace(tzinfo=timezone.utc)
        return {"first": first, "releases": count, "note": note}

    def judge(self, lang, name, private=False):
        where = "PyPI" if lang == "py" else "npm"
        close = lookalike(name, lang)
        hint = f"; did you mean {close}?" if close else "."
        f = self.facts(lang, name)
        line = {"language": lang, "name": name, "exists": bool(f), "first_published": None, "releases": 0}
        if not f:
            if private:
                return line, Finding("check", "registry", lang, name, f"{name} is not on public {where}. This project uses another index, so it may be private; make sure nobody can claim the public name")
            f = Finding("problem", "registry", lang, name, f"{where} has no package called {name}{hint} It may be made up, and anyone could register it")
            f.absent = True
            return line, f
        age = (datetime.now(timezone.utc) - f["first"]).days if f["first"] else None
        line.update(first_published=f["first"].date().isoformat() if f["first"] else None, releases=f["releases"])
        about = f"first published {line['first_published'] or 'unknown'}, {f['releases']} release{'s' * (f['releases'] != 1)}"
        worries = [f["note"]] if f["note"] else []
        if not f["releases"]:
            worries += [] if f["note"] else ["it has no releases to install"]
        elif age is not None and age < self.new_days:
            worries.append(f"it is only {age} day{'s' * (age != 1)} old")
        if close and not (age is not None and age >= 365 and f["releases"] >= 10):
            worries.append(f"its name is close to the popular {close}")
        if worries:
            return line, Finding("flag", "registry", lang, name, f"{name} on {where}: {', and '.join(worries)} ({about})")
        return line, None

    def run(self, jobs):
        def one(job):
            try:
                return (*self.judge(*job), None)
            except (ConnectionError, ValueError, TypeError, AttributeError) as e:
                return None, None, f"{job[1]}: {e}"
        with ThreadPoolExecutor(8) as pool:
            rows = list(pool.map(one, jobs))
        return [r[0] for r in rows if r[0]], [r[1] for r in rows if r[1]], [r[2] for r in rows if r[2]]


# ---------------------------------------------------------------- output

def show(findings, limit=4):
    for f in findings:
        print(f"{'PROBLEM   ' if f.level == 'problem' else 'CHECK THIS'}  {f.text}")
        places = list(dict.fromkeys(f.places))
        if places:
            print("            " + ", ".join(places[:limit]) + (f" and {len(places) - limit} more" if len(places) > limit else ""))


def finish(findings, failed, as_json, extra, summary):
    order = {"problem": 0, "flag": 1, "check": 2}
    findings = sorted(findings, key=lambda f: (not f.absent, order[f.level], f.kind, f.lang, f.name))
    code = 1 if any(f.level != "check" for f in findings) else 2 if failed else 0
    if as_json:
        print(json.dumps({"exit": code, **extra, "findings": [f.as_dict() for f in findings], "lookup_failed": failed}, indent=1))
        return code
    show(findings)
    for e in failed[:5]:
        print(f"COULD NOT LOOK UP  {e}")
    if len(failed) > 5:
        print(f"COULD NOT LOOK UP  {len(failed) - 5} more")
    problems = sum(f.level == "problem" for f in findings)
    flags = sum(f.level == "flag" for f in findings)
    checks = len(findings) - problems - flags
    bits = [f"{problems} problem{'s' * (problems != 1)}"] if problems else []
    bits += [f"{flags} package{'s' * (flags != 1)} to look at before installing"] if flags else []
    bits += [f"{checks} to check"] if checks else []
    bits += [f"{len(failed)} lookup{'s' * (len(failed) != 1)} failed, so this is incomplete"] if failed else []
    print(", ".join(bits) or summary)
    return code


def vet(args, reg):
    jobs = []
    for item in args.vet:
        lang, _, name = item.partition(":")
        lang = {"pypi": "py", "py": "py", "npm": "js", "js": "js"}.get(lang)
        name = re.sub(r"(?<=.)(?:@|[=<>~!\[]).*", "", name)
        if not lang or not re.match(r"(?:@[\w.~-]+/)?[\w.~-]+$", name):
            raise CannotCheck(f"write --vet names as pypi:NAME or npm:NAME, not {item!r}")
        jobs.append((lang, name))
    rows, flags, failed = reg.run(jobs)
    if not args.json:
        for r in rows:
            print(describe(r))
    return finish(flags, failed, args.json, {"registry": rows}, "nothing odd in the registry data. That does not mean the code is safe or the right package")


def check(args, reg):
    root = Path(args.path).resolve()
    if not root.is_dir():
        raise CannotCheck(f"no such folder: {args.path}")
    now = Analysis(root, read_worktree(root), True, args.unused_dev)
    if not sum(now.count.values()):
        raise CannotCheck("no Python or JavaScript/TypeScript files could be read here" + "".join(f"\n  {p}: {e}" for p, e in now.unread[:5]))
    langs = [l for l in ("py", "js") if now.count[l]]
    if not any(now.p.scopes[l] for l in langs) and now.uncovered:
        names = sorted({n for l in now.uncovered.values() for n in l})
        raise CannotCheck("no dependency file found to compare with. Imported from outside: " + ", ".join(names[:20]))
    findings, ask, older = now.findings, dict(now.ask), 0
    added = None
    if args.since:
        old = Analysis(root, read_ref(root, args.since), False, args.unused_dev)
        seen = {f.id for f in old.findings}
        older = sum(f.id in seen for f in findings)
        findings = [f for f in findings if f.id not in seen]
        had = {(d.lang, d.key) for d in old.p.deps}
        fresh = {(d.lang, d.key): d for d in now.p.deps if (d.lang, d.key) not in had}
        added = sorted({d.name for d in fresh.values()})
        ask = {k: v for k, v in ask.items() if k not in old.ask}
        pool = fresh.values()
    else:
        pool = now.p.deps
    rows, failed, skipped = [], [], 0
    jobs = dict.fromkeys(ask)
    for d in pool:
        if d.kind == "build" and not args.since:
            continue
        if d.lookup and d.name not in now.p.names[d.lang]:
            jobs[(d.lang, d.real if d.lang == "js" else d.key)] = None
        else:
            skipped += 1
    todo = {(l, norm(n) if l == "py" else n): (l, n, now.p.private[l]) for l, n in jobs if not (l == "js" and n.split("/")[0] in now.p.private_scopes)}
    skipped += len(jobs) - len(todo)
    if args.online:
        for f in findings:
            f.ask = norm(f.ask) if f.ask and f.lang == "py" else f.ask
        rows, flags, failed = reg.run([(l, n, private) for (l, n), (_, _, private) in todo.items()])
        declared = {(d.lang, d.real if d.lang == "js" else d.key) for d in now.p.deps}
        findings = merge(findings, flags, declared)
    waiting = [] if args.online else sorted(n for _, n, _ in todo.values())
    manifests = [m for m in now.p.manifests]
    if not args.json:
        counts = [f"{now.count[l]} {n} file{'s' * (now.count[l] != 1)}" for l, n in (("py", "Python"), ("js", "JS/TS")) if now.count[l]]
        print(f"read {' and '.join(counts)}, compared with {', '.join(manifests[:6]) or 'no dependency file'}" + (f" and {len(manifests) - 6} more" if len(manifests) > 6 else ""))
        if args.since:
            print(f"packages added since {args.since}: {', '.join(added) or 'none'}" + (f" ({older} older finding{'s' * (older != 1)} hidden; run without --since to see {'them' if older != 1 else 'it'})" if older else ""))
        if args.online:
            print(f"looked up {len(rows)} package{'s' * (len(rows) != 1)}" + (f"; {skipped} local, private or non-registry left out" if skipped else ""))
            for row in rows:
                if args.since or len(rows) <= 30 or (row["exists"] and row["releases"] < FEW_RELEASES):
                    print("  " + describe(row))
    extra = {"files": now.count, "manifests": manifests, "added": added, "older_findings": older, "registry": rows, "not_looked_up": waiting, "names_matched": now.renamed,
             "guarded_undeclared": sorted(n for _, n in now.guarded), "not_read": [{"file": p, "why": e} for p, e in now.unread],
             "not_compared": {l: sorted(v) for l, v in now.uncovered.items()}}
    code = finish(findings, failed, args.json, extra, "nothing new since " + args.since if args.since else "every import that could be read is declared" if now.unread or now.uncovered else "every import is declared")
    if args.json:
        return code
    if waiting:
        what = "added since " + args.since if args.since else "declared or missing"
        print(f"NOT LOOKED UP: {len(waiting)} package{'s' * (len(waiting) != 1)} {what} ({', '.join(waiting[:6])}{', ...' if len(waiting) > 6 else ''}). "
              "Nothing here shows they are real. Run again with --online, or --vet NAME, before installing")
    if now.renamed:
        print("import name = package: " + ", ".join(f"{k} = {v}" for k, v in sorted(now.renamed.items())[:12]))
    if now.guarded:
        print("optional imports, not declared: " + ", ".join(sorted({n for _, n in now.guarded})[:12]))
    for lang, names in now.uncovered.items():
        print(f"not compared: {'Python' if lang == 'py' else 'JS/TS'} code outside any dependency file imports " + ", ".join(sorted(names)[:10]))
    for p, e in now.unread[:5]:
        print(f"not read: {p}: {e}")
    if len(now.unread) > 5:
        print(f"not read: {len(now.unread) - 5} more files")
    return code


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("path", nargs="?", default=".", help="project root (default: current folder)")
    ap.add_argument("--since", metavar="REF", help="report only what is new compared with this git ref")
    ap.add_argument("--online", action="store_true", help="ask PyPI and npm about each package (sends package names)")
    ap.add_argument("--vet", nargs="+", metavar="NAME", help="only look up these, before installing: pypi:requests npm:left-pad")
    ap.add_argument("--new-days", type=int, default=90, help="a package younger than this is flagged (default 90)")
    ap.add_argument("--unused-dev", action="store_true", help="also list unused development packages; expect some command-line tools")
    ap.add_argument("--json", action="store_true", help="machine-readable output")
    ap.add_argument("--pypi-url", default="https://pypi.org", help="another PyPI-style server")
    ap.add_argument("--npm-url", default="https://registry.npmjs.org", help="another npm registry")
    args = ap.parse_args()
    if (args.since or "").startswith("-"):
        ap.error("--since can't start with a dash")
    reg = Registry(args.pypi_url, args.npm_url, args.new_days)
    try:
        return vet(args, reg) if args.vet else check(args, reg)
    except CannotCheck as e:
        print(f"could not check: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    try:
        code = main()
        sys.stdout.flush()
        sys.exit(code)
    except BrokenPipeError:
        os.dup2(os.open(os.devnull, os.O_WRONLY), 1)
        sys.exit(2)
    except KeyboardInterrupt:
        sys.exit(2)
    except Exception as e:
        print(f"could not check: internal error: {type(e).__name__}: {e}", file=sys.stderr)
        sys.exit(2)
