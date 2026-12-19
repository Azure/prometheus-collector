// Email workflow and watchdog for the prometheus-collector release train.
//
// Email workflow. The release-train engine, which runs in the terminal of the SRE Agent ci-prom-release-train, POSTs
// JSON to the HTTP trigger of this Consumption Logic App, which sends the message from a shared mailbox through the
// Office 365 Outlook connector:
//
//   { "to": "<a@x>;<b@y>", "subject": "[prometheus-collector release ...] ...", "htmlBody": "<p>...</p>", "importance": "Normal" }
//
// Responses: 202 sent | 400 rejected (schema, recipient allow-list, subject prefix, body size) | 502 send failed.
//
// Callers authenticate with a Microsoft Entra token for the agent's user-assigned managed identity: the OAuth policy
// accepts only tokens with the expected issuer, audience and app ID. SAS authentication is disabled, so requests must
// not carry the sig query parameter, and one that does is refused. The URL to configure (config.json
// email.logicAppUrl) is the trigger callback URL with the sig parameter removed (keep api-version, sp and sv); it
// isn't a secret. The recipient allow-list, subject prefix and body cap still limit what a compromised caller could
// send.
//
// Watchdog. A second Consumption workflow runs every hour at minute 10 (UTC), reads the train's heartbeat from
// raw.githubusercontent.com and emails the alias through the same Office 365 connection when the heartbeat is
// missing or stale. A metric alert on failed runs of either workflow emails the alias through an action group, which
// doesn't depend on the Office 365 connection.
//
// One manual step remains after the first deployment: authorize the Office 365 API connection in the portal (Edit API
// connection > Authorize > Save) with an account that has Send As permission on the shared mailbox. Later
// deployments should pass deployConnection=false so the authorized connection is not reset. See README.md.

metadata description = 'Release-train email workflow (Consumption Logic App with an Entra-authenticated HTTP trigger that sends mail from a shared mailbox via the Office 365 Outlook connector), heartbeat watchdog workflow, and failed-runs alerts.'

@description('Azure region for all resources. Defaults to the resource group location.')
param location string = resourceGroup().location

@description('Name of the Logic App (Consumption) workflow.')
@minLength(1)
@maxLength(80)
param workflowName string = 'prometheus-release-train-email'

@description('Name of the Office 365 Outlook API connection.')
@minLength(1)
@maxLength(80)
param connectionName string = 'prometheus-release-train-office365'

@description('Create or update the Office 365 API connection. Set to false on later deployments (allow-list or watchdog changes) to leave the authorized connection untouched, because updating it can reset its authorization.')
param deployConnection bool = true

@description('Shared mailbox address the email is sent from. The account that authorizes the API connection needs Send As permission on it.')
@minLength(3)
param sharedMailbox string

@description('Recipients the email workflow may send to. Every ";"-separated entry of the request "to" field must match one of these (trimmed, case-insensitive), otherwise the request is rejected with HTTP 400.')
@minLength(1)
param allowedRecipients array = [
  'ci-prometheus-aks-addons@microsoft.com'
]

@description('The request subject must start with this prefix, otherwise the request is rejected with HTTP 400.')
@minLength(1)
param requiredSubjectPrefix string = '[prometheus-collector release'

@description('Maximum length of htmlBody in characters. Longer requests are rejected with HTTP 400.')
@minValue(1)
param maxBodyChars int = 200000

@description('Optional caller IP ranges (CIDR) allowed to call the HTTP trigger. Empty allows any caller IP, which the release train needs because the agent\'s outbound addresses are not fixed.')
param allowedCallerIpRanges array = []

@description('Client ID of the agent\'s user-assigned managed identity (ci-prom-release-train-id). The HTTP trigger accepts only tokens issued to this identity (appid claim).')
@minLength(36)
@maxLength(36)
param uamiClientId string = 'bdf85de3-711a-40fe-b0f6-1d0848d36a17'

@description('Microsoft Entra tenant that issues the caller\'s token (iss claim https://sts.windows.net/<tenantId>/). Defaults to the deployment tenant.')
@minLength(36)
@maxLength(36)
param tenantId string = tenant().tenantId

@description('Audience (aud claim) of the caller\'s token. Must equal email.tokenResource in tools/release-train/config.json, including the trailing slash. Defaults to the Resource Manager endpoint (https://management.azure.com/ in Azure public cloud).')
@minLength(1)
param tokenAudience string = environment().resourceManager

@description('Optional Log Analytics workspace resource ID. When set, WorkflowRuntime logs of both workflows are sent to it.')
param logAnalyticsWorkspaceId string = ''

@description('Name of the watchdog Logic App (Consumption) workflow.')
@minLength(1)
@maxLength(80)
param watchdogWorkflowName string = 'prometheus-release-train-watchdog'

@description('State of the watchdog workflow. Deploy Disabled for the shadow run (dry runs write no heartbeat) and Enabled at go-live, after the first live tick has written the heartbeat. The email workflow is always Enabled.')
@allowed([
  'Enabled'
  'Disabled'
])
param watchdogState string = 'Enabled'

@description('Heartbeat file that the release-train engine writes after every live tick. The watchdog reads it without authentication.')
@minLength(1)
param heartbeatUrl string = 'https://raw.githubusercontent.com/Azure/prometheus-collector/refs/release-train/heartbeat/heartbeat.json'

@description('Address that receives watchdog emails and failed-runs alerts.')
@minLength(3)
param alertEmail string = 'ci-prometheus-aks-addons@microsoft.com'

@description('SRE Agent portal page of the agent, linked from watchdog emails.')
@minLength(1)
param agentPortalUrl string = 'https://sre.azure.com/agents/subscriptions/13d371f9-5a39-46d5-8e1b-60158c49db84/resourceGroups/containerinsights-sre/providers/Microsoft.App/agents/ci-prom-release-train'

@description('The heartbeat is stale when its last completed tick is more than this many hours old.')
@minValue(1)
param staleHours int = 2

@description('While the heartbeat is stale, the watchdog emails again every this many hours. A missing or unreadable heartbeat is reported at the runs whose UTC hour is a multiple of this value, so use a divisor of 24.')
@minValue(1)
param repeatHours int = 6

@description('Repeat interval in hours for stale-heartbeat emails while the train is stopped (the heartbeat says "stopped": true).')
@minValue(1)
param stoppedRepeatHours int = 24

@description('Name of the action group that emails alertEmail when runs of either workflow fail.')
@minLength(1)
@maxLength(260)
param actionGroupName string = 'prometheus-release-train-alerts'

@description('Tags applied to all resources.')
param tags object = {}

var office365ManagedApiId = subscriptionResourceId('Microsoft.Web/locations/managedApis', location, 'office365')
var office365ConnectionId = resourceId('Microsoft.Web/connections', connectionName)
var normalizedAllowedRecipients = map(allowedRecipients, recipient => toLower(trim(recipient)))
var office365ConnectionParameter = {
  office365: {
    connectionId: office365ConnectionId
    connectionName: connectionName
    id: office365ManagedApiId
  }
}

// The HTTP trigger accepts only Entra tokens issued to the agent's managed identity, and SAS authentication is
// disabled, so the callback URL without its sig parameter grants nothing. The caller IP restriction is optional.
// sasAuthenticationPolicy isn't in the Bicep type of Microsoft.Logic/workflows@2019-05-01 (typed directly it raises
// warning BCP037), so the policy is a variable merged with union() below.
var triggerAccessControl = {
  openAuthenticationPolicies: {
    policies: {
      releaseTrainUami: {
        type: 'AAD'
        claims: [
          {
            name: 'iss'
            value: 'https://sts.windows.net/${tenantId}/'
          }
          {
            name: 'aud'
            value: tokenAudience
          }
          {
            name: 'appid'
            value: uamiClientId
          }
        ]
      }
    }
  }
  sasAuthenticationPolicy: {
    state: 'Disabled'
  }
}
var callerIpAccessControl = empty(allowedCallerIpRanges)
  ? {}
  : {
      allowedCallerIpAddresses: map(allowedCallerIpRanges, ipRange => { addressRange: ipRange })
    }

resource office365Connection 'Microsoft.Web/connections@2016-06-01' = if (deployConnection) {
  name: connectionName
  location: location
  tags: tags
  properties: {
    displayName: 'prometheus-collector release train (${sharedMailbox})'
    api: {
      id: office365ManagedApiId
    }
  }
}

resource workflow 'Microsoft.Logic/workflows@2019-05-01' = {
  name: workflowName
  location: location
  tags: tags
  dependsOn: [
    office365Connection
  ]
  properties: {
    state: 'Enabled'
    accessControl: {
      triggers: union(triggerAccessControl, callerIpAccessControl)
    }
    parameters: {
      '$connections': {
        value: office365ConnectionParameter
      }
      allowedRecipients: {
        value: normalizedAllowedRecipients
      }
      requiredSubjectPrefix: {
        value: requiredSubjectPrefix
      }
      maxBodyChars: {
        value: maxBodyChars
      }
      sharedMailbox: {
        value: sharedMailbox
      }
    }
    definition: {
      '$schema': 'https://schema.management.azure.com/providers/Microsoft.Logic/schemas/2016-06-01/workflowdefinition.json#'
      contentVersion: '1.0.0.0'
      // Values come from properties.parameters above. The empty defaults fail closed: with no allowed recipients
      // every request is rejected.
      parameters: {
        '$connections': {
          type: 'Object'
          defaultValue: {}
        }
        allowedRecipients: {
          type: 'Array'
          defaultValue: []
          metadata: {
            description: 'Lowercased recipient allow-list.'
          }
        }
        requiredSubjectPrefix: {
          type: 'String'
          defaultValue: ''
          metadata: {
            description: 'Required subject prefix.'
          }
        }
        maxBodyChars: {
          type: 'Int'
          defaultValue: 0
          metadata: {
            description: 'Maximum htmlBody length in characters.'
          }
        }
        sharedMailbox: {
          type: 'String'
          defaultValue: ''
          metadata: {
            description: 'Shared mailbox the email is sent from.'
          }
        }
      }
      triggers: {
        manual: {
          type: 'Request'
          kind: 'Http'
          // Requests that do not match the schema are rejected with HTTP 400 before a run starts.
          operationOptions: 'EnableSchemaValidation'
          inputs: {
            method: 'POST'
            schema: {
              type: 'object'
              properties: {
                to: {
                  type: 'string'
                  description: 'Recipients separated by ";". Each one must be in the allow-list.'
                }
                subject: {
                  type: 'string'
                  description: 'Must start with the required subject prefix.'
                }
                htmlBody: {
                  type: 'string'
                  description: 'HTML body, at most maxBodyChars characters.'
                }
                importance: {
                  type: 'string'
                  enum: [
                    'Low'
                    'Normal'
                    'High'
                  ]
                  default: 'Normal'
                }
              }
              required: [
                'to'
                'subject'
                'htmlBody'
              ]
            }
          }
        }
      }
      actions: {
        // Recipients from the request that are not in the allow-list. Empty entries (for example from a trailing
        // ';') are not in the list either, so they are rejected too.
        Filter_disallowed_recipients: {
          type: 'Query'
          runAfter: {}
          inputs: {
            from: '''@split(coalesce(triggerBody()?['to'], ''), ';')'''
            where: '''@not(contains(parameters('allowedRecipients'), toLower(trim(item()))))'''
          }
        }
        // One message per failed check; an empty result means the request is valid.
        Collect_validation_errors: {
          type: 'Query'
          runAfter: {
            Filter_disallowed_recipients: [
              'Succeeded'
            ]
          }
          inputs: {
            from: [
              '''@if(empty(body('Filter_disallowed_recipients')), '', concat('Recipient not allowed: ', join(body('Filter_disallowed_recipients'), '; ')))'''
              '''@if(startsWith(coalesce(triggerBody()?['subject'], ''), parameters('requiredSubjectPrefix')), '', concat('Subject must start with ', parameters('requiredSubjectPrefix')))'''
              '''@if(lessOrEquals(length(coalesce(triggerBody()?['htmlBody'], '')), parameters('maxBodyChars')), '', concat('htmlBody is longer than ', string(parameters('maxBodyChars')), ' characters'))'''
            ]
            where: '''@not(empty(item()))'''
          }
        }
        Check_request_is_valid: {
          type: 'If'
          runAfter: {
            Collect_validation_errors: [
              'Succeeded'
            ]
          }
          expression: {
            and: [
              {
                equals: [
                  '''@length(body('Collect_validation_errors'))'''
                  0
                ]
              }
            ]
          }
          actions: {
            // Office 365 Outlook operation SharedMailboxSendEmailV2: "Send an email from a shared mailbox (V2)".
            // Few, short retries and the action timeout keep the response inside the 120-second limit for
            // synchronous requests, so a slow send returns 502 instead of a gateway timeout.
            Send_email: {
              type: 'ApiConnection'
              runAfter: {}
              limit: {
                timeout: 'PT90S'
              }
              inputs: {
                host: {
                  connection: {
                    name: '''@parameters('$connections')['office365']['connectionId']'''
                  }
                }
                method: 'post'
                path: '/v2/SharedMailbox/Mail'
                body: {
                  MailboxAddress: '''@parameters('sharedMailbox')'''
                  To: '''@triggerBody()?['to']'''
                  Subject: '''@triggerBody()?['subject']'''
                  Body: '''@triggerBody()?['htmlBody']'''
                  Importance: '''@coalesce(triggerBody()?['importance'], 'Normal')'''
                }
                retryPolicy: {
                  type: 'fixed'
                  count: 2
                  interval: 'PT10S'
                }
              }
            }
            // Runs after Send_email succeeded, failed or timed out. Response actions are not supported in parallel
            // branches, so the 202 and 502 responses are the two sides of one condition instead.
            Check_send_result: {
              type: 'If'
              runAfter: {
                Send_email: [
                  'Succeeded'
                  'Failed'
                  'TimedOut'
                ]
              }
              expression: {
                and: [
                  {
                    equals: [
                      '''@actions('Send_email')?['status']'''
                      'Succeeded'
                    ]
                  }
                ]
              }
              actions: {
                Respond_sent: {
                  type: 'Response'
                  kind: 'Http'
                  runAfter: {}
                  inputs: {
                    statusCode: 202
                    headers: {
                      'Content-Type': 'application/json'
                    }
                    body: {
                      status: 'sent'
                    }
                  }
                }
              }
              else: {
                actions: {
                  Respond_send_failed: {
                    type: 'Response'
                    kind: 'Http'
                    runAfter: {}
                    inputs: {
                      statusCode: 502
                      headers: {
                        'Content-Type': 'application/json'
                      }
                      body: {
                        status: 'failed'
                        actionStatus: '''@actions('Send_email')?['status']'''
                        code: '''@actions('Send_email')?['code']'''
                        error: '''@actions('Send_email')?['error']'''
                        details: '''@actions('Send_email')?['outputs']?['body']'''
                      }
                    }
                  }
                  Terminate_send_failed: {
                    type: 'Terminate'
                    runAfter: {
                      Respond_send_failed: [
                        'Succeeded'
                      ]
                    }
                    inputs: {
                      runStatus: 'Failed'
                      runError: {
                        code: 'SendFailed'
                        message: 'The Office 365 send action failed. See the Send_email action in this run.'
                      }
                    }
                  }
                }
              }
            }
          }
          else: {
            actions: {
              Respond_rejected: {
                type: 'Response'
                kind: 'Http'
                runAfter: {}
                inputs: {
                  statusCode: 400
                  headers: {
                    'Content-Type': 'application/json'
                  }
                  body: {
                    status: 'rejected'
                    errors: '''@body('Collect_validation_errors')'''
                  }
                }
              }
              // Marks rejected requests as failed runs so they stand out in run history and logs.
              Terminate_rejected: {
                type: 'Terminate'
                runAfter: {
                  Respond_rejected: [
                    'Succeeded'
                  ]
                }
                inputs: {
                  runStatus: 'Failed'
                  runError: {
                    code: 'RequestRejected'
                    message: '''@join(body('Collect_validation_errors'), ' | ')'''
                  }
                }
              }
            }
          }
        }
      }
      outputs: {}
    }
  }
}

// 2021-05-01-preview is the newest diagnostic settings API; the non-preview versions (2016-09-01 and older) are the
// legacy single-setting API.
resource workflowDiagnostics 'Microsoft.Insights/diagnosticSettings@2021-05-01-preview' = if (!empty(logAnalyticsWorkspaceId)) {
  name: 'release-train-email-logs'
  scope: workflow
  properties: {
    workspaceId: logAnalyticsWorkspaceId
    logs: [
      {
        category: 'WorkflowRuntime'
        enabled: true
      }
    ]
  }
}

// Watchdog. Every hour at minute 10 (UTC) it reads the heartbeat and emails alertEmail when the heartbeat is missing
// or stale. Each run decides from the current time alone, without stored state: a stale heartbeat is reported in
// the first hour after it becomes stale and then every repeatHours (stoppedRepeatHours while the train is stopped);
// a missing or unreadable one at the runs whose UTC hour is a multiple of repeatHours.
resource watchdog 'Microsoft.Logic/workflows@2019-05-01' = {
  name: watchdogWorkflowName
  location: location
  tags: tags
  dependsOn: [
    office365Connection
  ]
  properties: {
    state: watchdogState
    parameters: {
      '$connections': {
        value: office365ConnectionParameter
      }
      sharedMailbox: {
        value: sharedMailbox
      }
      alertEmail: {
        value: alertEmail
      }
      heartbeatUrl: {
        value: heartbeatUrl
      }
      agentPortalUrl: {
        value: agentPortalUrl
      }
      staleHours: {
        value: staleHours
      }
      repeatHours: {
        value: repeatHours
      }
      stoppedRepeatHours: {
        value: stoppedRepeatHours
      }
    }
    definition: {
      '$schema': 'https://schema.management.azure.com/providers/Microsoft.Logic/schemas/2016-06-01/workflowdefinition.json#'
      contentVersion: '1.0.0.0'
      // Values come from properties.parameters above.
      parameters: {
        '$connections': {
          type: 'Object'
          defaultValue: {}
        }
        sharedMailbox: {
          type: 'String'
          defaultValue: ''
        }
        alertEmail: {
          type: 'String'
          defaultValue: ''
        }
        heartbeatUrl: {
          type: 'String'
          defaultValue: ''
        }
        agentPortalUrl: {
          type: 'String'
          defaultValue: ''
        }
        staleHours: {
          type: 'Int'
          defaultValue: 2
        }
        repeatHours: {
          type: 'Int'
          defaultValue: 6
        }
        stoppedRepeatHours: {
          type: 'Int'
          defaultValue: 24
        }
      }
      triggers: {
        // Every hour at minute 10. Without a start time the schedule is in UTC.
        Hourly: {
          type: 'Recurrence'
          recurrence: {
            frequency: 'Day'
            interval: 1
            schedule: {
              hours: range(0, 24)
              minutes: [
                10
              ]
            }
          }
        }
      }
      actions: {
        // The scheduled time rather than the start time, so the hourly windows below don't drift.
        Now: {
          type: 'Compose'
          runAfter: {}
          inputs: '''@coalesce(trigger()?['scheduledTime'], utcNow())'''
        }
        What_to_check: {
          type: 'Compose'
          runAfter: {
            Now: [
              'Succeeded'
            ]
          }
          inputs: '''<p><b>What to check</b></p>
<ul>
<li>The agent in the <a href="@{parameters('agentPortalUrl')}">SRE Agent portal</a>: the status and run history of the scheduled tasks release-train-driver and release-train-worker, the monthly AAU limit, and errors in the threads of the latest runs.</li>
<li>The agent's GitHub connection (Builder &gt; Code Access): connected through the GitHub App, with the prometheus-collector repository listed.</li>
<li>The stop state: when the train was stopped on purpose (<code>/release stop</code> on the control issue and both scheduled tasks paused), this email is expected and repeats every @{parameters('stoppedRepeatHours')} hours until the train resumes.</li>
<li>The lease and the heartbeat: in a chat with the agent, run <code>python3 /root/sreagent/terminalRoot/codeRefs/prometheus-collector/tools/release-train/conductor.py lease-status --json</code>.</li>
</ul>
<p>Runbook: <a href="https://github.com/Azure/prometheus-collector/blob/main/tools/release-train/agent/README.md#13-troubleshooting">Troubleshooting in tools/release-train/agent/README.md</a>.</p>'''
        }
        // No authentication: the heartbeat ref is public. A non-2xx response fails this action.
        Get_heartbeat: {
          type: 'Http'
          runAfter: {
            What_to_check: [
              'Succeeded'
            ]
          }
          inputs: {
            method: 'GET'
            uri: '''@parameters('heartbeatUrl')'''
            retryPolicy: {
              type: 'fixed'
              count: 2
              interval: 'PT30S'
            }
          }
        }
        // Fails when the body isn't JSON.
        Parse_heartbeat: {
          type: 'Compose'
          runAfter: {
            Get_heartbeat: [
              'Succeeded'
            ]
          }
          inputs: '''@json(string(body('Get_heartbeat')))'''
        }
        // Whole minutes since the last completed tick (one minute is 600000000 ticks). Fails when lastTick.at is
        // missing or isn't a timestamp.
        Age_minutes: {
          type: 'Compose'
          runAfter: {
            Parse_heartbeat: [
              'Succeeded'
            ]
          }
          inputs: '''@div(sub(ticks(outputs('Now')), ticks(outputs('Parse_heartbeat')?['lastTick']?['at'])), 600000000)'''
        }
        // Runs whatever happened above, so a missing heartbeat is reported by email rather than failing the run.
        Check_heartbeat_readable: {
          type: 'If'
          runAfter: {
            Age_minutes: [
              'Succeeded'
              'Failed'
              'Skipped'
              'TimedOut'
            ]
          }
          expression: {
            and: [
              {
                equals: [
                  '''@actions('Age_minutes')?['status']'''
                  'Succeeded'
                ]
              }
            ]
          }
          actions: {
            Check_stale_window: {
              type: 'If'
              runAfter: {}
              expression: {
                and: [
                  {
                    greater: [
                      '''@outputs('Age_minutes')'''
                      '''@mul(parameters('staleHours'), 60)'''
                    ]
                  }
                  {
                    less: [
                      '''@mod(sub(outputs('Age_minutes'), mul(parameters('staleHours'), 60)), mul(if(equals(outputs('Parse_heartbeat')?['stopped'], true), parameters('stoppedRepeatHours'), parameters('repeatHours')), 60))'''
                      60
                    ]
                  }
                ]
              }
              actions: {
                // Every branch of each if() is safe to evaluate, whatever the heartbeat holds.
                Heartbeat_lines: {
                  type: 'Compose'
                  runAfter: {}
                  inputs: [
                    '''@concat('Last completed tick: ', string(coalesce(outputs('Parse_heartbeat')?['lastTick']?['at'], 'unknown')))'''
                    '''@concat('Run: ', string(coalesce(outputs('Parse_heartbeat')?['lastTick']?['run'], 'unknown')))'''
                    '''@concat('Command: ', string(coalesce(outputs('Parse_heartbeat')?['lastTick']?['command'], 'unknown')))'''
                    '''@concat('Status: ', string(coalesce(outputs('Parse_heartbeat')?['lastTick']?['status'], 'unknown')))'''
                    '''@concat('Error classes: ', if(empty(join(coalesce(outputs('Parse_heartbeat')?['lastTick']?['errors'], createArray()), ', ')), 'none', join(coalesce(outputs('Parse_heartbeat')?['lastTick']?['errors'], createArray()), ', ')))'''
                    '''@concat('Last error: ', if(equals(outputs('Parse_heartbeat')?['lastError'], null), 'none', concat(string(coalesce(outputs('Parse_heartbeat')?['lastError']?['class'], 'unknown')), ' at ', string(coalesce(outputs('Parse_heartbeat')?['lastError']?['at'], 'unknown')))))'''
                    '''@concat('Stopped: ', if(equals(outputs('Parse_heartbeat')?['stopped'], true), 'yes', 'no'))'''
                  ]
                }
                // The heartbeat comes from a public ref; escape it before it goes into HTML.
                Escape_heartbeat_lines: {
                  type: 'Select'
                  runAfter: {
                    Heartbeat_lines: [
                      'Succeeded'
                    ]
                  }
                  inputs: {
                    from: '''@outputs('Heartbeat_lines')'''
                    select: '''@replace(replace(replace(item(), '&', '&amp;'), '<', '&lt;'), '>', '&gt;')'''
                  }
                }
                Send_stale_email: {
                  type: 'ApiConnection'
                  runAfter: {
                    Escape_heartbeat_lines: [
                      'Succeeded'
                    ]
                  }
                  inputs: {
                    host: {
                      connection: {
                        name: '''@parameters('$connections')['office365']['connectionId']'''
                      }
                    }
                    method: 'post'
                    path: '/v2/SharedMailbox/Mail'
                    body: {
                      MailboxAddress: '''@parameters('sharedMailbox')'''
                      To: '''@parameters('alertEmail')'''
                      Subject: '''[prometheus-collector release] WATCHDOG: no completed tick for @{div(outputs('Age_minutes'), 60)}h'''
                      Body: '''<p>The release train has not completed a tick for @{div(outputs('Age_minutes'), 60)} hours. The watchdog reports a heartbeat older than @{parameters('staleHours')} hours.</p>
<p><b>Last heartbeat</b><br>
@{join(body('Escape_heartbeat_lines'), '<br>')}</p>
@{outputs('What_to_check')}
<p>While the heartbeat stays stale, this email repeats every @{if(equals(outputs('Parse_heartbeat')?['stopped'], true), parameters('stoppedRepeatHours'), parameters('repeatHours'))} hours.</p>'''
                      Importance: 'High'
                    }
                    retryPolicy: {
                      type: 'fixed'
                      count: 2
                      interval: 'PT10S'
                    }
                  }
                }
              }
            }
          }
          else: {
            actions: {
              Check_missing_window: {
                type: 'If'
                runAfter: {}
                expression: {
                  and: [
                    {
                      equals: [
                        '''@mod(int(formatDateTime(outputs('Now'), 'HH')), parameters('repeatHours'))'''
                        0
                      ]
                    }
                  ]
                }
                actions: {
                  Missing_reason: {
                    type: 'Compose'
                    runAfter: {}
                    inputs: '''@if(not(equals(actions('Get_heartbeat')?['status'], 'Succeeded')), concat('the request failed (HTTP status ', string(coalesce(actions('Get_heartbeat')?['outputs']?['statusCode'], 'none')), ')'), if(not(equals(actions('Parse_heartbeat')?['status'], 'Succeeded')), 'the file is not valid JSON', 'the file has no valid lastTick.at timestamp'))'''
                  }
                  Send_missing_email: {
                    type: 'ApiConnection'
                    runAfter: {
                      Missing_reason: [
                        'Succeeded'
                      ]
                    }
                    inputs: {
                      host: {
                        connection: {
                          name: '''@parameters('$connections')['office365']['connectionId']'''
                        }
                      }
                      method: 'post'
                      path: '/v2/SharedMailbox/Mail'
                      body: {
                        MailboxAddress: '''@parameters('sharedMailbox')'''
                        To: '''@parameters('alertEmail')'''
                        Subject: '[prometheus-collector release] WATCHDOG: heartbeat missing'
                        Body: '''<p>The release-train watchdog could not read the heartbeat: @{outputs('Missing_reason')}.</p>
<p>Heartbeat: <a href="@{parameters('heartbeatUrl')}">@{parameters('heartbeatUrl')}</a></p>
<p>The engine writes the heartbeat at the end of every live tick, so it is missing before the first live tick and after the heartbeat ref is deleted.</p>
@{outputs('What_to_check')}
<p>While the heartbeat stays missing, this email repeats at the runs whose UTC hour is a multiple of @{parameters('repeatHours')}.</p>'''
                        Importance: 'High'
                      }
                      retryPolicy: {
                        type: 'fixed'
                        count: 2
                        interval: 'PT10S'
                      }
                    }
                  }
                }
              }
            }
          }
        }
      }
      outputs: {}
    }
  }
}

resource watchdogDiagnostics 'Microsoft.Insights/diagnosticSettings@2021-05-01-preview' = if (!empty(logAnalyticsWorkspaceId)) {
  name: 'release-train-watchdog-logs'
  scope: watchdog
  properties: {
    workspaceId: logAnalyticsWorkspaceId
    logs: [
      {
        category: 'WorkflowRuntime'
        enabled: true
      }
    ]
  }
}

// Failed-runs alerts. Email through an action group, which doesn't depend on the Office 365 connection, so they
// still arrive when that connection is broken.
resource alertActionGroup 'Microsoft.Insights/actionGroups@2023-01-01' = {
  name: actionGroupName
  location: 'global'
  tags: tags
  properties: {
    groupShortName: 'rt-alerts'
    enabled: true
    emailReceivers: [
      {
        name: 'release-train-alias'
        emailAddress: alertEmail
        useCommonAlertSchema: true
      }
    ]
  }
}

// A run fails when the email workflow rejects a request or can't send it, and when either workflow's email action
// fails.
resource runsFailedAlerts 'Microsoft.Insights/metricAlerts@2018-03-01' = [
  for target in [
    {
      name: workflow.name
      id: workflow.id
    }
    {
      name: watchdog.name
      id: watchdog.id
    }
  ]: {
    name: '${target.name}-runs-failed'
    location: 'global'
    tags: tags
    properties: {
      description: 'Runs of the Logic App ${target.name} failed. See the workflow run history.'
      severity: 2
      enabled: true
      scopes: [
        target.id
      ]
      evaluationFrequency: 'PT1H'
      windowSize: 'PT1H'
      criteria: {
        'odata.type': 'Microsoft.Azure.Monitor.SingleResourceMultipleMetricCriteria'
        allOf: [
          {
            criterionType: 'StaticThresholdCriterion'
            name: 'RunsFailed'
            metricNamespace: 'Microsoft.Logic/workflows'
            metricName: 'RunsFailed'
            operator: 'GreaterThan'
            threshold: 0
            timeAggregation: 'Total'
          }
        ]
      }
      autoMitigate: true
      actions: [
        {
          actionGroupId: alertActionGroup.id
        }
      ]
    }
  }
]

@description('Name of the email Logic App workflow.')
output workflowName string = workflow.name

@description('Resource ID of the email Logic App workflow.')
output workflowId string = workflow.id

@description('Name of the watchdog Logic App workflow.')
output watchdogWorkflowName string = watchdog.name

@description('Name of the Office 365 API connection.')
output connectionName string = connectionName

@description('Portal link to the "Edit API connection" blade, where the connection is authorized.')
output connectionAuthorizationPortalUrl string = '${environment().portal}/#@${tenant().tenantId}/resource${office365ConnectionId}/edit'
