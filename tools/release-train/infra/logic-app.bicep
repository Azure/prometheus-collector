// Email relay for the prometheus-collector release train.
//
// The release-train conductor POSTs JSON to the HTTP trigger of this Consumption Logic App, which sends the
// message from a shared mailbox through the Office 365 Outlook connector:
//
//   { "to": "<a@x>;<b@y>", "subject": "[prometheus-collector release ...] ...", "htmlBody": "<p>...</p>", "importance": "Normal" }
//
// Responses: 202 sent | 400 rejected (schema, recipient allow-list, subject prefix, body size) | 502 send failed.
//
// The trigger callback URL carries a SAS signature and is a bearer secret. It is never output; when keyVaultName is
// set it is written to the Key Vault secret 'rt-logicapp-url'. The recipient allow-list, subject prefix and body cap
// limit what a leaked URL can be used for.
//
// One manual step remains after the first deployment: authorize the Office 365 API connection in the portal (Edit API
// connection > Authorize > Save) with an account that has Send As permission on the shared mailbox. Later
// deployments should pass deployConnection=false so the authorized connection is not reset. See README.md.

metadata description = 'Release-train email relay: Consumption Logic App with an HTTP trigger that sends mail from a shared mailbox via the Office 365 Outlook connector.'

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

@description('Create or update the Office 365 API connection. Set to false on later deployments (callback URL rotation, allow-list changes) to leave the authorized connection untouched, because updating it can reset its authorization.')
param deployConnection bool = true

@description('Shared mailbox address the email is sent from. The account that authorizes the API connection needs Send As permission on it.')
@minLength(3)
param sharedMailbox string

@description('Recipients the relay may send to. Every ";"-separated entry of the request "to" field must match one of these (trimmed, case-insensitive), otherwise the request is rejected with HTTP 400.')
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

@description('Optional caller IP ranges (CIDR) allowed to call the HTTP trigger. Empty allows any caller IP, which is needed for Azure DevOps hosted agents because their IPs are dynamic.')
param allowedCallerIpRanges array = []

@description('Optional Log Analytics workspace resource ID. When set, WorkflowRuntime logs are sent to it.')
param logAnalyticsWorkspaceId string = ''

@description('Optional name of an existing Key Vault in this resource group. When set, the trigger callback URL is written to its secret rt-logicapp-url.')
@maxLength(24)
param keyVaultName string = ''

@description('Tags applied to all resources.')
param tags object = {}

var office365ManagedApiId = subscriptionResourceId('Microsoft.Web/locations/managedApis', location, 'office365')
var office365ConnectionId = resourceId('Microsoft.Web/connections', connectionName)
var normalizedAllowedRecipients = map(allowedRecipients, recipient => toLower(trim(recipient)))
var storeCallbackUrl = !empty(keyVaultName)
var callbackUrlSecretName = 'rt-logicapp-url'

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
    accessControl: empty(allowedCallerIpRanges)
      ? null
      : {
          triggers: {
            allowedCallerIpAddresses: map(allowedCallerIpRanges, ipRange => { addressRange: ipRange })
          }
        }
    parameters: {
      '$connections': {
        value: {
          office365: {
            connectionId: office365ConnectionId
            connectionName: connectionName
            id: office365ManagedApiId
          }
        }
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

resource manualTrigger 'Microsoft.Logic/workflows/triggers@2019-05-01' existing = {
  parent: workflow
  name: 'manual'
}

// The placeholder name keeps the template valid when no vault is configured; nothing is deployed in that case.
resource keyVault 'Microsoft.KeyVault/vaults@2026-02-01' existing = if (storeCallbackUrl) {
  name: storeCallbackUrl ? keyVaultName : 'not-configured'
}

resource callbackUrlSecret 'Microsoft.KeyVault/vaults/secrets@2026-02-01' = if (storeCallbackUrl) {
  parent: keyVault
  name: callbackUrlSecretName
  tags: tags
  properties: {
    value: manualTrigger.listCallbackUrl().value
    contentType: 'Logic App HTTP trigger callback URL'
    attributes: {
      enabled: true
    }
  }
}

@description('Name of the Logic App workflow.')
output workflowName string = workflow.name

@description('Resource ID of the Logic App workflow.')
output workflowId string = workflow.id

@description('Name of the Office 365 API connection.')
output connectionName string = connectionName

@description('Portal link to the "Edit API connection" blade, where the connection is authorized.')
output connectionAuthorizationPortalUrl string = '${environment().portal}/#@${tenant().tenantId}/resource${office365ConnectionId}/edit'
