import os, json, logging
from datetime import datetime, timezone
import boto3, pymysql
logger=logging.getLogger(); logger.setLevel(logging.INFO)
ssm=boto3.client("ssm"); sm=boto3.client("secretsmanager")
PREFIX=os.environ.get("SSM_PREFIX","/medislot/dev").rstrip("/") + "/db"
def db():
    def param(k): return ssm.get_parameter(Name=f"{PREFIX}/{k}",WithDecryption=True)["Parameter"]["Value"]
    secret=json.loads(sm.get_secret_value(SecretId=param("secret-arn"))["SecretString"])
    return pymysql.connect(host=param("endpoint"),port=int(param("port")),user=param("username"),password=secret["password"],database=param("name"),cursorclass=pymysql.cursors.DictCursor,connect_timeout=10,autocommit=False)

from boto3.dynamodb.conditions import Key
ddb=boto3.resource("dynamodb"); events=boto3.client("events")
offers=ddb.Table(os.environ["HOLD_OFFERS_TABLE_NAME"]); waitlist=ddb.Table(os.environ["WAITLIST_TABLE_NAME"]); BUS=os.environ["EVENT_BUS_NAME"]
counters=ddb.Table(os.environ["WAITLIST_COUNTER_TABLE_NAME"]); patient_slots=ddb.Table(os.environ["PATIENT_SLOT_WAITLIST_TABLE_NAME"])
def lambda_handler(event,context):
    now=datetime.now(timezone.utc).isoformat(); expired=[]
    for offer_status in ("ACTIVE", "EXPIRING"):
        response=offers.query(IndexName="status-expiry-index",KeyConditionExpression=Key("status").eq(offer_status) & Key("expires_at").lte(now))
        expired.extend(response.get("Items",[]))
        while response.get("LastEvaluatedKey"):
            response=offers.query(IndexName="status-expiry-index",KeyConditionExpression=Key("status").eq(offer_status) & Key("expires_at").lte(now),ExclusiveStartKey=response["LastEvaluatedKey"]); expired.extend(response.get("Items",[]))
    count=0
    for offer in expired:
        if offer.get("status") == "ACTIVE":
            try:
                offers.update_item(Key={"offer_id":offer["offer_id"]},UpdateExpression="SET #s=:expiring",ConditionExpression="#s=:active AND expires_at<=:now",ExpressionAttributeNames={"#s":"status"},ExpressionAttributeValues={":expiring":"EXPIRING",":active":"ACTIVE",":now":now})
            except offers.meta.client.exceptions.ConditionalCheckFailedException: continue
        connection=db()
        try:
            connection.begin()
            with connection.cursor() as cur:
                cur.execute("UPDATE appointment_slot_holds SET status='RELEASED' WHERE offer_id=%s AND status='ACTIVE'",(offer["offer_id"],))
                if cur.rowcount == 1:
                    cur.execute("UPDATE appointment_slot SET held_count=GREATEST(held_count-1,0), status=CASE WHEN booked_count+held_count-1<capacity THEN 'AVAILABLE' ELSE status END, version=version+1 WHERE slot_id=%s AND held_count>0",(int(offer["slot_id"]),))
                    if cur.rowcount != 1: raise RuntimeError("Hold ledger released but slot held_count could not be decremented; reconcile required")
            connection.commit()
        except Exception: connection.rollback(); raise
        finally: connection.close()
        try:
            waitlist.update_item(Key={"slot_id":offer["slot_id"],"joined_key":offer["joined_key"]},UpdateExpression="SET #s=:expired, expired_at=:now",ConditionExpression="#s=:offered",ExpressionAttributeNames={"#s":"status"},ExpressionAttributeValues={":expired":"OFFER_EXPIRED",":offered":"OFFERED",":now":now})
        except waitlist.meta.client.exceptions.ConditionalCheckFailedException:
            # A retry may find the waitlist row already transitioned.
            pass
        # Expired offers are no longer active waitlist registrations. Keep the
        # user's existing max-five counter and duplicate-prevention index in sync.
        try:
            ddb.meta.client.transact_write_items(TransactItems=[
                {"Update":{"TableName":counters.table_name,"Key":{"patient_id":{"S":str(offer["patient_id"])}},"UpdateExpression":"SET active_count=active_count-:one","ConditionExpression":"active_count >= :one","ExpressionAttributeValues":{":one":{"N":"1"}}}},
                {"Delete":{"TableName":patient_slots.table_name,"Key":{"patient_slot_key":{"S":str(offer["patient_id"])+"#"+str(offer["slot_id"])}},"ConditionExpression":"waitlist_id=:wid","ExpressionAttributeValues":{":wid":{"S":str(offer["waitlist_id"])}}}}
            ])
        except ddb.meta.client.exceptions.TransactionCanceledException:
            logger.warning("Waitlist counter/uniqueness cleanup was already applied or needs reconciliation for offer %s",offer["offer_id"])
        publish_result=events.put_events(Entries=[{"EventBusName":BUS,"Source":"medislot.appointments","DetailType":"SlotSeatFreed","Detail":json.dumps({"eventId":"hold-expired-"+offer["offer_id"],"slotId":offer["slot_id"],"reason":"WAITLIST_HOLD_EXPIRED"})}])
        if publish_result.get("FailedEntryCount",0):
            raise RuntimeError(f"Could not publish seat-freed event for expired offer {offer['offer_id']}")
        offers.update_item(Key={"offer_id":offer["offer_id"]},UpdateExpression="SET #s=:expired, expired_at=:now",ConditionExpression="#s=:expiring",ExpressionAttributeNames={"#s":"status"},ExpressionAttributeValues={":expired":"EXPIRED",":expiring":"EXPIRING",":now":now})
        count+=1
    return {"expiredOffers":count}
