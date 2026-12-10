#!/bin/sh
# An example client of the PubDex read API, version 1, that needs nothing
# but a POSIX shell and curl. It asks a running read service for
#
#   1. the first page of publications, two to a page so that paging shows;
#   2. the next page, by following the first page's next_after once;
#   3. the first internal person of the first page of people, by id;
#   4. the source coverage of the publications,
#
# and prints each request, then the JSON the service answered, on a line of
# its own. The read service describes every route, parameter and answer in
# its OpenAPI document, GET /v1/openapi.json.
#
#   examples/curl.sh https://pubdex.example.org
#   API_BASE_URL=https://pubdex.example.org examples/curl.sh
#
# This example reads next_after and the person's id from the JSON with sed,
# which is enough for the service's compact answers; a real client parses
# the JSON with a JSON parser (jq, or a programming language's library).
#
# Exit status: 0 when every request succeeded; 2 for a usage error; curl's
# own status otherwise, for example 22 when the service answered with an
# HTTP error status, which curl names, or 7 when curl could not connect.
set -eu

usage() {
  echo "usage: examples/curl.sh [BASE_URL]"
  echo "  BASE_URL, or else the environment variable API_BASE_URL, is the address"
  echo "  the read service answers at, for example https://pubdex.example.org"
}

case $# in
  0) base=${API_BASE_URL:-} ;;
  1) base=$1 ;;
  *) usage >&2; exit 2 ;;
esac
case $base in
  -h | --help) usage; exit 0 ;;
  http://?* | https://?*) ;;
  "") echo "examples/curl.sh: no base URL given" >&2; usage >&2; exit 2 ;;
  *) echo "examples/curl.sh: the base URL has to start with http:// or https://" >&2; usage >&2; exit 2 ;;
esac
base=${base%/}

# get <path>: prints the request and the answer, and leaves the answer in
# $body; curl ends the script on an HTTP error status or a failed connection.
get() {
  printf 'GET %s\n' "$1"
  body=$(curl --fail --silent --show-error --proto '=http,https' --max-time 30 \
    --header 'Accept: application/json' "$base$1")
  printf '%s\n' "$body"
}

get '/v1/publications?limit=2'
next_after=$(printf '%s\n' "$body" | sed -n 's/.*"next_after":\([0-9][0-9]*\)}$/\1/p')
if [ -n "$next_after" ]; then
  get "/v1/publications?limit=2&after=$next_after"
else
  echo "# the first page is the last one: there is no next page to follow"
fi

get '/v1/people?limit=1'
person=$(printf '%s\n' "$body" | sed -n 's/^{"items":\[{"id":\([0-9][0-9]*\),.*/\1/p')
if [ -n "$person" ]; then
  get "/v1/people/$person"
else
  echo "# the service serves no internal person yet"
fi

get /v1/coverage
