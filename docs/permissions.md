# Permissions per operation: Inoreader

The connector signs in with **Inoreader OAuth 2** (the connector's application credentials plus a
user's authorization). Inoreader has exactly two scopes: **read** (default, read all feeds) and
**write** (manage subscriptions and tags). The operations declare their own scope in their
descriptions ("Requires the 'write' OAuth scope"): every read operation runs with `read`, the
four that change the account need `write`. Rows quote the operation description or name the
endpoint the call uses - the *inferred from code* mark is on the endpoint-to-scope mapping where
the description does not spell it out.

| Operation | Inoreader endpoint | OAuth scope (least privileged) | Source |
|---|---|---|---|
| Fetch Articles (`fetch_articles`) | GET /stream/contents/{stream} (Data Ingestion window) | **read** *inferred from code* | [Inoreader API - stream contents](https://www.inoreader.com/developers/stream-contents) |
| Get Stream Contents (`get_stream_contents`) | GET /stream/contents/{stream} (full articles, filter + page) | **read** *inferred from code* | same |
| Get Article IDs (`get_item_ids`) | GET /stream/items/ids | **read** *inferred from code* | [Inoreader API - item IDs](https://www.inoreader.com/developers/items-ids) |
| Get Subscriptions (`get_subscriptions`) | GET /subscription/list | **read** *inferred from code* | [Inoreader API - subscription list](https://www.inoreader.com/developers/subscription-list) |
| Get Folders and Tags (`get_tags`) | GET /tag/list | **read** *inferred from code* | [Inoreader API - tag list](https://www.inoreader.com/developers/tag-list) |
| Get Unread Counts (`get_unread_counts`) | GET /unread-count | **read** *inferred from code* | [Inoreader API - unread count](https://www.inoreader.com/developers/unread-count) |
| Get User Information (`get_user_info`) | GET /user-info (also the health check) | **read** *inferred from code* | [Inoreader API - user info](https://www.inoreader.com/developers/user-info) |
| Add Subscription (`add_subscription`) | POST /subscription/quickadd | **write** - quoted in the operation description | [Inoreader API - quick add](https://www.inoreader.com/developers/quickadd) |
| Edit Subscription (`edit_subscription`) | POST /subscription/edit | **write** - quoted in the operation description | [Inoreader API - subscription edit](https://www.inoreader.com/developers/subscription-edit) |
| Tag Articles (`edit_tag`) | POST /edit-tag (mark read/unread, star, like, tag) | **write** - quoted in the operation description | [Inoreader API - edit tag](https://www.inoreader.com/developers/edit-tag) |
| Mark Stream as Read (`mark_all_as_read`) | POST /mark-all-as-read | **write** - quoted in the operation description | [Inoreader API - mark all as read](https://www.inoreader.com/developers/mark-all-as-read) |
| Execute API Request (`execute_api_request`) | any Inoreader API path with the configured token (full URLs refused) | the scope of whatever it calls - approve only the `write` scope for configurations whose playbooks subscribe/unsubscribe, and leave read-only ones at `read` *inferred from code* | [Inoreader API](https://www.inoreader.com/developers/) |

## Who grants what

- **At Inoreader**: authorize the connector's app for the account - read-only integrations only
  need the default `read` grant; ask for `write` in the OAuth flow only when a playbook subscribes
  or marks read. The Inoreader AppVault key pair belongs to the connector, the user token to the
  account.
- **In FortiSOAR**: untag reads as analyst work; `add_subscription`/`edit_subscription`/
  `mark_all_as_read` change the account and belong to the feed-curation roles. `execute_api_request`
  inherits the account's OAuth rights, so keep it to authoring roles ([FortiSOAR Connectors Guide,
  Role-based Access Control](https://docs.fortinet.com/document/fortisoar/8.0.1/connectors-guide)).
