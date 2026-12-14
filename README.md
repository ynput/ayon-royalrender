# RoyalRender addon
RoyalRender integration for AYON.

### Installation

Files from `ayon-royalrender/client/ayon_royalrender/rr_root/render_apps` needs to be copied to `RR_ROOT`.

Each render node needs to have AYON Launcher executable installed. Default location is set in `rrConfig.AYON`.

### Expected environment variables set on Render nodes

Render jobs needs to get environment variables set and controlled by AYON for particular render node.
For this reason `injection` of environment variables process is triggered for each of the nodes. Process
runs `ayon_console --headless addon applications extractenvironments PATH_TO_EXTRACTED_FILE`.

For this it needs to now location of `ayon_console` which should be get from config of AYON rrApp, but currently
it is not technically possible.

So each render node need to have these environment variables set:
- AYON_SERVER_URL (http://localhost:5000)
- AYON_API_KEY (api key of newly created service account in AYON)
- AYON_EXECUTABLE (path to ayon_console on this particular machine)

Optional:
- AYON_SITE_ID (enables sharing of extracted environments, see below)

### Shared extracted environments

Extracting environments starts AYON and queries the server, which is slow and loads the server when many
render nodes start the same job. When `AYON_SITE_ID` is set on render nodes, environments are extracted only
once per job and group of render nodes with the same `AYON_SITE_ID`, user and OS. Other nodes wait for and
reuse the result stored in `.ayon_env_cache` folder next to the rendered images. The publish job deletes it
unless the staging directory is persistent. Without `AYON_SITE_ID` each node extracts its own environments.

Use the same `AYON_SITE_ID` only on render nodes that resolve the same environments (same roots, paths
of applications etc.).

These environment variables can be set on the job to change the behavior:
- AYON_EXTRACT_ENVIRONMENT_TIMEOUT (seconds to wait for another node to extract environments, default 60,
  then the node extracts its own)
- AYON_ENV_CACHE_PER_HOST (extract once per job and render node, if environments differ per machine)